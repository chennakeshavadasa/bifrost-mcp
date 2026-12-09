"""Race task 4, scripted mode: a 5-sigma failure rate at 5 corners, through
Bifrost, virtuoso-bridge-lite and skillbridge.

ROADMAP.md, "The proof: a task race", task 4. The job: how often does the
SKY130 5T OTA race task 3 sized (its seed-0 proposal) fail an offset limit
of +/- 8 mV, under threshold mismatch on its input pair and load mirror, at
each of the corners tt, ss, ff, sf and fs (27 C)? About one part in 3 to
50 million: 5.0 to 5.5 sigma. benchmark/yield/sky130_offset.py has the
circuit, the variation (four threshold shifts, Pelgrom's law with an assumed
constant) and the reference answer every estimate is checked against (line
sampling with quadrature, a different method from Bifrost's).

Each corner is estimated by importance sampling (``highsigma.HighSigma``,
target: a 95 % interval within 10 % of the estimate) with a seed per corner
(seed + i at the i-th corner), so every lane must simulate the same points
at each corner in the same order; that is checked. Plain Monte Carlo cannot
do this job: for the same precision it needs about 384 / p runs a corner,
1.3 billion at the worst corner (computed, not run).

A round is what it is on Virtuoso: an OCEAN script written to the EDA host,
OCEAN started on it in the background, its log read to see that it ended
cleanly, and its results table read. Each lane does those four things with
its own means (as in race task 3, benchmark/tasks/design_race.py):

* Bifrost, as a mission: ``high_sigma_mission`` with the five corners, then
  ``mission_status`` (which waits). One script a round holds every
  unfinished corner's runs; the mission's thread writes it over SSH, starts
  OCEAN with ag_runOcean over the SKILL relay and reads the log (on its own
  schedule) and the table over SSH. Budget: 100,000 simulations (the most),
  so only each corner's target stops it, as by hand.
* Bifrost, by hand: what the tools give an agent stepping it: one
  ``high_sigma_start`` a corner (max_sims 20,000, the most), then per round
  ``run_ocean``, ``check_sim_log`` and ``high_sigma_step``, the corners one
  after another (one OCEAN at a time: one licence, as the mission uses).
* virtuoso-bridge-lite and skillbridge: the same four steps a round through
  their own means (design_race.py's VblFiles and SkillbridgeFiles), one
  script a round holding every unfinished corner, as the mission writes it.
  The harness plays the agent's part with Bifrost's script writer, table
  parser and estimator (``mission.make_estimating``, the mission's engine):
  an agent on either would have to write all three. That favours them.

Every lane but the mission is given a perfect wait: it reads the log once,
the moment the round has ended (the harness knows). The mission finds out by
reading the log, on its own schedule, over the link.

The EDA host has no Virtuoso and no OCEAN. The stand-in Virtuoso passes each
start to this harness, which plays OCEAN on the EDA host (``YieldSim``): it
reads the script, takes each run's corner from the modelFile line before it
and its threshold shifts from its row's tags, simulates the runs in ngspice
(sky130_offset.OffsetSim: many operating points in one ngspice, one per core
on the server's cores) and writes the table, each value as the script's
agMeasure prints it (%.6g), then the log's end.

Recorded per lane and seed: wall time, rounds, simulations, time
simulating, every step's count and time, polls and how long each round
waited to be read (the mission), the tool calls an agent would make, and
each corner's estimate, interval and simulations. Checked after the clock
stops: the same points at every corner as every other lane, every script
arriving as sent, every read matching the file on disk, and every corner's
estimate within 20 % of the reference (twice the 10 % target; an honest
interval misses that by chance about once in 10,000). Whether each 95 %
interval holds the reference is counted, not required. A lane that fails a
check scores nothing; its time is kept.

The rig is benchmark/competitors/bench.py's (benchmark/REPORT.md, section 5):

    export SKY130_PDK=<dir>/sky130A          # see benchmark/design/sky130.py
    python3 benchmark/yield/sky130_offset.py  # the reference, once
    taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/yield_race.py \\
        --vbl <virtuoso-bridge-lite checkout> --skillbridge <skillbridge checkout>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import shutil
import statistics
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "benchmark" / "yield"))

import design_race as dr  # noqa: E402
import sky130_offset as so  # noqa: E402

bench = dr.bench
ANALYSES = {"dc": {}}
MEASURES = [{"name": so.METRIC, "expr": so.EXPR, "needs": "dc"}]
#: Where the corners' models are, as the agent hands them to OCEAN; the
#: harness's OCEAN reads only the section.
MODELS = "/pdk/sky130A/libs.tech/ngspice/sky130.lib.spice"
CORNERS = {"processes": {c: [[MODELS, c]] for c in so.CORNERS}, "temps": [so.TEMP]}
BATCH = 250
TARGET = 0.1
MISSION_BUDGET = 100_000
HAND_MAX_SIMS = 20_000
#: An estimate is right within this of the reference.
TOLERANCE = 0.2
REFERENCE = REPO / "benchmark" / "results" / "yield_reference.json"
OUT = REPO / "benchmark" / "results" / "yield_race.json"

LANES = {
    "bifrost_mission": {"tool": "Bifrost", "way": "as a mission",
                        "how": "high_sigma_mission with five corners and mission_status; "
                               "the mission's thread writes each round's script over SSH, "
                               "starts OCEAN with ag_runOcean over the SKILL relay and "
                               "reads the log and table over SSH"},
    "bifrost_hand": {"tool": "Bifrost", "way": "by hand",
                     "how": "high_sigma_start a corner, then run_ocean, check_sim_log and "
                            "high_sigma_step a round, corner after corner; scripts over "
                            "SSH (verified), ag_runOcean over the SKILL relay, log and "
                            "table over SSH"},
    "vbl": {"tool": "virtuoso-bridge-lite", "way": "by hand",
            "how": "SSHRunner.upload and download (OpenSSH, ControlMaster) for the files; "
                   "execute_skill through its tunnel and daemon for system(); one script "
                   "a round for every corner"},
    "skillbridge": {"tool": "skillbridge", "way": "by hand",
                    "how": "every step a SKILL call through its Workspace, over ssh -N -L "
                           "to its Unix socket: benchWrite, system(), benchFile; one script "
                           "a round for every corner"},
}

SECTION = re.compile(r'list\("[^"]*" "([^"]*)"\)')


# -- the EDA host's simulator -------------------------------------------------

class YieldSim(dr.EdaSim):
    """OCEAN on the EDA host for the offset bench: each run at the corner
    its modelFile line names, with the threshold shifts its tags carry."""

    def __init__(self, cores: list[int], pdk: Path, user: str) -> None:
        super().__init__(cores, pdk, user)
        self.osim = so.OffsetSim(cores, pdk)

    def _play(self, entry: dict) -> None:
        try:
            text = Path(entry["script"]).read_bytes()
            entry["script_sha"] = dr.sha(text)
            body = text.decode("ascii")
            banner = (f"OCEAN (the benchmark's simulator): replaying {entry['script']}\n"
                      .encode())
            self._write(entry["log"], banner)
            table = dr.TABLE.search(body).group(1)
            head = dr.HEADER.search(body)
            names = dr.MEASURE.findall(body)
            runs, corner = [], None
            for line in body.splitlines():
                if line.startswith("modelFile("):
                    corner = SECTION.findall(line)[-1]
                    continue
                m = dr.AGRUN.match(line)
                if not m:
                    continue
                pairs = dict(item.split("=", 1) for item in m.group(2).split())
                if corner not in so.CORNERS or pairs.get("process", corner) != corner:
                    raise RuntimeError(f"run {m.group(1)}: corner {corner!r}, "
                                       f"tags {pairs.get('process')!r}")
                shifts = tuple(pairs[f"dvt_{d}"] for d in so.DEVICES)
                runs.append((m.group(1), m.group(2), corner,
                             float(pairs.get("temp", so.TEMP)), shifts))
            entry.update(table=table, points=[(c, s) for _, _, c, _, s in runs])
            t0 = time.monotonic()
            outs = self.osim.run([(c, t, tuple(float(x) for x in s))
                                  for _, _, c, t, s in runs])
            entry["sim_s"] = time.monotonic() - t0
            lines = [f"AGRES v=1 bench={head.group(1)}{head.group(2)}"]
            for (label, tags, *_), got in zip(runs, outs):
                row = f"ROW run={label} {tags}"
                if got is None:
                    lines.append(row + " status=error")
                    continue
                lines.append(" ".join([row, "status=ok",
                                       *(f"{n}={self._value(n, got)}" for n in names)]))
            lines.append(f"AGEND rows={len(runs)}")
            table_bytes = ("\n".join(lines) + "\n").encode()
            entry["table_sha"] = dr.sha(table_bytes)
            self._write(table, table_bytes)
            log = banner + f"{len(runs)} runs\nAG_OCEAN_DONE\nAG_OCEAN_DONE\n".encode()
            entry["log_sha"] = dr.sha(log)
            self._write(entry["log"], log)
        except Exception as exc:  # noqa: BLE001
            entry["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            entry["finished"] = time.monotonic()
            entry["done"].set()

    @staticmethod
    def _value(name: str, got: dict) -> str:
        """A measure as agMeasure prints it: %.6g, or nan."""
        if name == so.METRIC:
            return f"{got[so.METRIC]:.6g}"
        if name.startswith("i_"):                 # a supply current the bench adds
            return f"{abs(got['idd_a']):.6g}"
        return "nan"


# -- Bifrost's session --------------------------------------------------------

def prepare(srv) -> dict:
    """The bench planned and the block cleared through block_alone, as an
    agent would have done before (untimed), and the parts every lane writes
    its scripts from."""
    from bifrost_mcp.journal import Journal
    s = srv.SESSION
    s.journal = Journal(Path(tempfile.mkdtemp(prefix="yrace_")) / "prepare.jsonl")
    s.benches, s.missions, s.high_sigma = {}, {}, {}
    srv.plan_testbench(dr.LIB, dr.CELL, dr.ROLES, pins=dr.PINS)
    if dr.BENCH not in s.benches:
        raise RuntimeError(f"plan_testbench did not plan {dr.BENCH}")
    dr.clear_tiers(srv)
    entry = srv._learning_setup("yrace", dr.BENCH, ANALYSES, MEASURES, so.SPEC, dr.BLOCK,
                                [], list(so.VARIATIONS), "a high-sigma estimate")
    if isinstance(entry, str):
        raise RuntimeError(entry)
    return entry


def corner_of(label: str) -> str:
    """A mission condition's corner: its label is <corner>_<temp>_<supply>."""
    return label.split("_", 1)[0]


# -- the lanes ----------------------------------------------------------------

def bifrost_hand(srv, eda: YieldSim, inst, seed: int) -> dict:
    calls: dict[str, list[float]] = {"high_sigma_start": [], "run_ocean": [],
                                     "check_sim_log": [], "high_sigma_step": []}

    def tool(key, fn, *a, **k):
        t0 = time.perf_counter()
        out = fn(*a, **k)
        calls[key].append(time.perf_counter() - t0)
        if out.startswith("["):
            raise RuntimeError(f"{key}: {out[:300]}")
        return json.loads(out)

    started = time.monotonic()
    rounds, results = 0, {}
    for i, corner in enumerate(so.CORNERS):
        name = f"hand{seed}_{corner}"
        out = tool("high_sigma_start", srv.high_sigma_start, name, dr.BENCH, ANALYSES,
                   MEASURES, so.VARIATIONS, so.SPEC, dr.BLOCK, max_sims=HAND_MAX_SIMS,
                   batch=BATCH, target=TARGET, seed=seed + i, temp=so.TEMP,
                   model_files=[[MODELS, corner]])
        while "script" in out:
            rounds += 1
            script = out["script"]
            log = script[:-len(".ocn")] + ".log"
            waiting = eda.expect(script)
            tool("run_ocean", srv.run_ocean, script, log, confirm=True)
            if not waiting["done"].wait(dr.ROUND_TIMEOUT_S):
                raise RuntimeError(f"{corner} round did not end")
            health = tool("check_sim_log", srv.check_sim_log, log)
            if not health.get("usable"):
                raise RuntimeError(f"{corner}: {health}")
            out = tool("high_sigma_step", srv.high_sigma_step, name)
        results[corner] = out
    wall = time.monotonic() - started
    return {"wall_s": wall, "rounds": rounds, "results": results,
            "tool_calls": sum(map(len, calls.values())),
            "tool_calls_least": len(so.CORNERS) + 2 * rounds,
            "tools": {k: {"n": len(v), "s": round(sum(v), 4)} for k, v in calls.items()},
            "steps": inst.take()}


def bifrost_mission(srv, eda: YieldSim, inst, seed: int) -> dict:
    name = f"mission{seed}"
    calls: dict[str, list[float]] = {"high_sigma_mission": [], "mission_status": []}
    started = time.monotonic()
    t0 = time.perf_counter()
    out = srv.high_sigma_mission(name, dr.BENCH, ANALYSES, MEASURES, so.VARIATIONS,
                                 so.SPEC, dr.BLOCK, corners=CORNERS,
                                 budget={"sims": MISSION_BUDGET}, batch=BATCH,
                                 target=TARGET, seed=seed, confirm=True)
    calls["high_sigma_mission"].append(time.perf_counter() - t0)
    if out.startswith("["):
        raise RuntimeError(f"high_sigma_mission: {out[:300]}")
    while True:
        t0 = time.perf_counter()
        st = json.loads(asyncio.run(srv.mission_status(name, wait_s=600, events=0)))
        calls["mission_status"].append(time.perf_counter() - t0)
        if st["state"] != "running":
            break
    wall = time.monotonic() - started
    if st["state"] != "done" or st.get("outcome") != "estimate":
        raise RuntimeError(f"the mission ended {st['state']}, {st.get('outcome')}: "
                           f"{st.get('reason')}")
    conditions = (st.get("result") or {}).get("conditions") or {}
    return {"wall_s": wall, "rounds": st["spent"]["rounds"],
            "results": {corner_of(k): v for k, v in conditions.items()},
            "worst": ((st.get("result") or {}).get("worst") or {}).get("condition"),
            "tool_calls": sum(map(len, calls.values())), "tool_calls_least": 2,
            "tools": {k: {"n": len(v), "s": round(sum(v), 4)} for k, v in calls.items()},
            "steps": inst.take()}


def by_steps(files, entry: dict, eda: YieldSim, base: str, seed: int) -> dict:
    """A competitor's lane: each round's four steps through its own means;
    the agent's part (the script, the parse, the next runs) done with
    Bifrost's code, untimed apart from being inside the wall time."""
    import dataclasses

    from bifrost_mcp import mission
    from bifrost_mcp.ocean import expand_pvt, parse_table, render_script
    from bifrost_mcp.simcheck import check_log
    bench_ = entry["bench"]
    corners = {r.label: dataclasses.replace(r, fixed=bench_.fixed_variables)
               for r in expand_pvt(processes=CORNERS["processes"], temps=CORNERS["temps"],
                                   variables=bench_.supply_variables)}
    engine = mission.make_estimating(name=f"s{seed}", bench=dr.BENCH,
                                     variations=so.VARIATIONS, spec=so.SPEC,
                                     conditions=list(corners), batch=BATCH, target=TARGET,
                                     seed=seed)
    ops: dict[str, list[float]] = {"write": [], "start": [], "read_log": [], "read_table": []}
    reads: list[dict] = []
    sent: list[dict] = []

    def step(key, fn, *a):
        t0 = time.perf_counter()
        out = fn(*a)
        ops[key].append(time.perf_counter() - t0)
        return out

    started = time.monotonic()
    rounds = 0
    while True:
        cands = engine.next(MISSION_BUDGET - engine.sims)
        if not cands:
            break
        rounds += 1
        label = f"s{seed}_r{rounds}"
        script, log, table = (f"{base}/{label}.ocn", f"{base}/{label}.log",
                              f"{base}/{label}.txt")
        runs = [dataclasses.replace(corners[c.corner], label=c.label,
                                    desvars={**corners[c.corner].desvars, **c.values})
                for c in cands]
        text = render_script(lib=bench_.lib, cell=bench_.cell, analyses=entry["analyses"],
                             measures=entry["built"], runs=runs,
                             results_dir=f"{base}/{label}", table_path=table,
                             saves=entry["saves"], supplies=entry["supplies"],
                             title=f"yield race, seed {seed}, round {rounds}").encode("ascii")
        step("write", files.write, script, text)
        sent.append({"path": script, "sent_sha": dr.sha(text)})
        waiting = eda.expect(script)
        step("start", files.start, script, log)
        if not waiting["done"].wait(dr.ROUND_TIMEOUT_S):
            raise RuntimeError(f"round {rounds} did not end")
        got = step("read_log", files.read, log)
        reads.append({"path": log, "sha": dr.sha(got)})
        if not check_log(got.decode()).usable:
            raise RuntimeError(f"round {rounds}: the log is not usable")
        got = step("read_table", files.read, table)
        reads.append({"path": table, "sha": dr.sha(got)})
        engine.take(parse_table(got.decode(), entry["built"]))
    wall = time.monotonic() - started
    result = engine.result()
    return {"wall_s": wall, "rounds": rounds,
            "results": {corner_of(k): v for k, v in result["conditions"].items()},
            "worst": (result.get("worst") or {}).get("condition"),
            "tool_calls": 4 * rounds, "tool_calls_least": 4 * rounds,
            "ops": {k: {"n": len(v), "s": round(sum(v), 4),
                        "median_ms": round(1000 * statistics.median(v), 2) if v else None}
                    for k, v in ops.items()},
            "reads": reads, "sent": sent}


# -- checks after the clock stops ---------------------------------------------

def checks(out: dict, rounds: list[dict], reference_points: dict | None) -> dict:
    """What the lane did, against what the simulator saw."""
    flat = dr.checks(out, rounds, None)
    points: dict[str, list] = {c: [] for c in so.CORNERS}
    for r in rounds:
        for corner, shifts in r.get("points", []):
            points[corner].append(list(shifts))
    flat.pop("same_points")
    flat["points"] = points
    flat["same_points"] = reference_points is None or points == reference_points
    flat["simulations_by_corner"] = {c: len(v) for c, v in points.items()}
    return flat


def judge(results: dict, truth: dict) -> dict:
    """Every corner's estimate against the reference."""
    out = {}
    for corner in so.CORNERS:
        r = results.get(corner) or {}
        p, ci, ref = r.get("failure_probability"), r.get("ci95"), truth[corner]
        out[corner] = {
            "estimate": p, "ci95": ci, "reference": ref,
            "error": None if not p else p / ref - 1.0,
            "covered": bool(ci and ci[0] <= ref <= ci[1]),
            "relative_half_width": r.get("relative_half_width"),
            "sigma": r.get("sigma_equivalent"), "simulations": r.get("simulations"),
            "exploring_runs": r.get("exploring_runs"), "samples": r.get("samples"),
            "regions": len(r.get("regions") or []),
        }
    errors = [v["error"] for v in out.values()]
    rated = {c: v["estimate"] for c, v in out.items() if v["estimate"]}
    return {"corners": out,
            "within_tolerance": all(e is not None and abs(e) <= TOLERANCE for e in errors),
            "largest_error": max((abs(e) for e in errors if e is not None), default=None),
            "covered": sum(v["covered"] for v in out.values()),
            "worst": max(rated, key=rated.get) if rated else None}


def run_lane(key: str, lane, srv, eda: YieldSim, inst, entry, setup, seed: int,
             reference: dict, truth: dict) -> dict:
    base = f"/home/{setup.args.user}/{dr.RACE_DIR}/{key}"
    setup.ssh(f"rm -rf {base} {setup.bifrost}/sim && mkdir -p {base} "
              f"{setup.bifrost}/sim/{dr.BENCH}")
    eda.take()
    if inst is not None:
        inst.take()
    error = None
    try:
        if key == "bifrost_hand":
            out = bifrost_hand(srv, eda, inst, seed)
        elif key == "bifrost_mission":
            out = bifrost_mission(srv, eda, inst, seed)
        else:
            out = by_steps(lane, entry, eda, base, seed)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        out = {"wall_s": None, "steps": inst.take() if inst else []}
    rounds = eda.take()
    for r in rounds:                       # a start still running: let it end
        if "received" in r:
            r["done"].wait(dr.ROUND_TIMEOUT_S)
    lost = [r["script"] for r in rounds if "received" not in r]
    if lost and error is None:
        error = f"OCEAN was never started for {lost[0]}"
    row = {"lane": key, "seed": seed, "error": error,
           **{k: v for k, v in out.items()
              if k not in ("steps", "reads", "sent", "results")}}
    if "steps" in out:
        row["ops"] = dr.bifrost_ops(out["steps"])
    if key == "bifrost_mission" and "steps" in out:
        row["polls"] = row["ops"]["read_log"]["n"]
        row["waited_s"] = dr.waiting(out["steps"], rounds)
    check = checks(out, rounds, reference.get(seed))
    if error is None and any(check["points"].values()):
        reference.setdefault(seed, check["points"])
    row["check"] = {k: v for k, v in check.items() if k != "points"}
    row["simulations"] = check["simulations"]
    row["sim_s"] = check["sim_s"]
    row["judged"] = judge(out.get("results") or {}, truth) if error is None else None
    row["right"] = (error is None and check["same_points"]
                    and check["scripts_arrived_as_sent"] and check["reads_match_disk"]
                    and not check["simulator_errors"]
                    and bool(row["judged"] and row["judged"]["within_tolerance"]))
    return row


def summary(rows: list[dict]) -> list[dict]:
    out = []
    for rtt in sorted({r["rtt_ms"] for r in rows}):
        for key in LANES:
            mine = [r for r in rows if r["rtt_ms"] == rtt and r["lane"] == key]
            good = [r for r in mine if r["wall_s"] is not None]
            if not mine:
                continue

            def med(f, good=good):
                vals = [f(r) for r in good]
                vals = [v for v in vals if v is not None]
                return float(f"{statistics.median(vals):.6g}") if vals else None

            def bridge(r):
                return sum(v["s"] for v in (r.get("ops") or {}).values())

            judged = [r["judged"] for r in good if r.get("judged")]
            out.append({
                "rtt_ms": rtt, "lane": key, "n": len(mine),
                "right": sum(r["right"] for r in mine),
                "wall_s": med(lambda r: r["wall_s"]),
                "sim_s": med(lambda r: r["sim_s"]),
                "bridge_s": med(bridge),
                "rounds": med(lambda r: r["rounds"]),
                "simulations": med(lambda r: r["simulations"]),
                "tool_calls": med(lambda r: r["tool_calls"]),
                "tool_calls_least": med(lambda r: r["tool_calls_least"]),
                "steps": med(lambda r: sum(v["n"] for v in (r.get("ops") or {}).values())),
                "polls": med(lambda r: r.get("polls")),
                "waited_s": med(lambda r: sum(r["waited_s"]) if "waited_s" in r else None),
                "largest_error": med(lambda r: (r.get("judged") or {}).get("largest_error")),
                "covered": sum(j["covered"] for j in judged),
                "estimates": len(so.CORNERS) * len(judged),
            })
    return out


def plain_monte_carlo(truth: dict) -> dict:
    """Runs plain Monte Carlo needs for the same 95 % precision: (1.96 /
    0.1)^2 (1 - p) / p a corner (computed, not run)."""
    each = {c: (1.96 / TARGET) ** 2 * (1 - p) / p for c, p in truth.items()}
    return {"by_corner": {c: float(f"{n:.3g}") for c, n in each.items()},
            "total": float(f"{sum(each.values()):.3g}")}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vbl", type=Path, required=True, help="virtuoso-bridge-lite checkout")
    ap.add_argument("--skillbridge", type=Path, required=True, help="skillbridge checkout")
    ap.add_argument("--user", default="eda")
    ap.add_argument("--port", type=int, default=2222)
    ap.add_argument("--key", default=str(Path.home() / ".ssh" / "bench_key"))
    ap.add_argument("--rtt", default="0,20", help="round trips to add, ms (0 = loopback)")
    ap.add_argument("--server-cores", default="2,3",
                    help="cores for the SSH server, the delay proxy and the simulator")
    ap.add_argument("--seeds", type=int, default=5)
    ap.add_argument("--lanes", default=",".join(LANES))
    ap.add_argument("--out", type=Path, default=OUT)
    args = ap.parse_args()

    import bifrost_mcp.ciw  # noqa: F401
    import bifrost_mcp.relay  # noqa: F401
    import bifrost_mcp.sshlink  # noqa: F401
    import skillbridge  # noqa: F401
    import virtuoso_bridge.virtuoso.basic.bridge  # noqa: F401
    from bifrost_mcp import mission
    from bifrost_mcp import server as srv

    root = logging.getLogger()           # as design_race.py: no rich handler
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(logging.WARNING)

    ref = json.loads(REFERENCE.read_text())
    if ref["limit_v"] != so.LIMIT or ref["variations"] != so.VARIATIONS:
        raise SystemExit(f"{REFERENCE} is for another limit or variation: run "
                         "benchmark/yield/sky130_offset.py again")
    truth = {c["corner"]: c["failure_probability"] for c in ref["corners"]}
    versions = bench.tool_versions(args)
    pdk = dr.sk.pdk_dir()
    keys = [k for k in args.lanes.split(",") if k]
    entry = prepare(srv)
    work = Path(tempfile.mkdtemp(prefix="bench_yield_race_"))
    rows, conditions, reference = [], [], {}
    try:
        with bench.rig(args, work) as (setup, token, cores):
            eda = YieldSim(cores or [0, 1], pdk, args.user)
            setup.ssh(f"echo {eda.port} > ~/bench/ocean_port")
            try:
                for rtt in [int(x) for x in args.rtt.split(",") if x.strip()]:
                    with bench.delayed(setup, args, cores, rtt) as condition:
                        conditions.append(condition)
                        rows += race(args, setup, token, srv, eda, entry, keys, rtt,
                                     reference, truth, work)
            finally:
                eda.close()
                setup.ssh(f"rm -rf ~/{dr.RACE_DIR} {setup.bifrost}/sim; true")
    finally:
        shutil.rmtree(work, ignore_errors=True)

    out = {
        "what": __doc__.split("\n\n")[0].replace("\n", " "),
        "environment": {**bench.environment(args, cores),
                        "simulator": "ngspice, SKY130 (slim model library, reltol 1e-6), "
                                     "many operating points in one ngspice, one per core "
                                     f"on cores {cores or [0, 1]}, played by the harness "
                                     "for every start the stand-in passes on (YieldSim)"},
        "tools": versions,
        "config": {"design": so.DESIGN, "variations": so.VARIATIONS, "spec": so.SPEC,
                   "expression": so.EXPR, "corners": list(so.CORNERS), "temp_c": so.TEMP,
                   "batch": BATCH, "target": TARGET, "mission_budget": MISSION_BUDGET,
                   "hand_max_sims": HAND_MAX_SIMS, "tolerance": TOLERANCE,
                   "seeds": args.seeds,
                   **{k.lower(): v for k, v in vars(mission).items()
                      if k.startswith("POLL_")}},
        "reference": {"failure_probability": truth,
                      "sigma": {c["corner"]: c["sigma_equivalent"] for c in ref["corners"]},
                      "worst_corner": ref["worst_corner"], "file": REFERENCE.name},
        "plain_monte_carlo": plain_monte_carlo(truth),
        "lanes": {k: LANES[k] for k in keys},
        "conditions": conditions,
        "summary": summary(rows),
        "rows": rows,
    }
    args.out.write_text(json.dumps(out, indent=1) + "\n")
    for s in out["summary"]:
        print(json.dumps(s))
    print(f"wrote {args.out}")


def race(args, setup, token, srv, eda: YieldSim, entry: dict, keys: list[str], rtt: int,
         reference: dict, truth: dict, work: Path) -> list[dict]:
    """Every seed through every lane at one round trip, the lanes' order
    turned each seed so drift falls on all of them alike."""
    tools = {}
    rows = []
    inst = None
    try:
        if {"bifrost_hand", "bifrost_mission"} & set(keys):
            tools["bifrost"] = bench.BifrostSkill(setup, "paramiko")
        if "vbl" in keys:
            tools["vbl"] = bench.VblSkill(setup, token)
        if "skillbridge" in keys:
            tools["skillbridge"] = bench.SkillbridgeSkill(setup, False)
        for tool in tools.values():
            tool.open()
            tool.call("plus(1 1)")          # warm, as the race does
        if "bifrost" in tools:
            inst = dr.wire(srv, tools["bifrost"], setup, work)
            dr.clear_tiers(srv)
        lanes = {"vbl": dr.VblFiles(tools["vbl"], work) if "vbl" in tools else None,
                 "skillbridge": (dr.SkillbridgeFiles(tools["skillbridge"])
                                 if "skillbridge" in tools else None)}
        for seed in range(args.seeds):
            turn = seed % len(keys)
            for key in keys[turn:] + keys[:turn]:
                row = run_lane(key, lanes.get(key), srv, eda,
                               inst if key.startswith("bifrost") else None, entry, setup,
                               seed, reference, truth)
                row["rtt_ms"] = rtt
                rows.append(row)
                j = row.get("judged") or {}
                print(f"  +{rtt} ms seed {seed} {key}: "
                      f"{format(row['wall_s'], '.2f') + ' s' if row['wall_s'] else 'error'}, "
                      f"{row.get('rounds')} rounds, {row['simulations']} sims, worst "
                      f"{j.get('worst')}, largest error "
                      f"{format(j['largest_error'], '.1%') if j.get('largest_error') is not None else '-'}"
                      f", right {row['right']}" + (f" ({row['error']})" if row["error"] else ""),
                      flush=True)
    finally:
        if inst is not None:
            inst.undo()
        for tool in tools.values():
            tool.close()
    return rows


if __name__ == "__main__":
    main()
