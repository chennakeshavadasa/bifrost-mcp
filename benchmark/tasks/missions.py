"""Missions, timed on SKY130 with ngspice: a sizing job handed over in one
call, against the same job stepped by hand.

ROADMAP.md layer 3 ("missions"); docs/missions.md says how they work. The
task is the benchmark's SKY130 5T OTA (benchmark/design/sky130.py: six
variables; dc gain at least 40 dB, unity-gain bandwidth at least 50 MHz,
phase margin at least 60 degrees; least power), sized by Bayesian
optimisation from the designer's start, with a budget of 200 simulations
(the design benchmark's) in batches of 4, for each seed. Then the proposal
is run at 15 corners: 5 process corners (tt, ss, ff, sf, fs) at -40, 27 and
125 C.

Each seed, both ways, the same engine (``bayesopt.BayesOpt``, as the bo_*
tools and a mission make it), the same simulator, the same cores:

* by hand: the rounds stepped as an agent steps ``bo_start`` and
  ``bo_step``: ask for a round, run its 4 simulations (one ngspice per core,
  pinned), hand the table back; then the 15 corners as one more run. The
  tool calls an agent makes for that: ``bo_start``, then per round
  ``run_ocean``, ``check_sim_log`` once and ``bo_step``, then
  ``pvt_script``, ``run_ocean``, ``check_sim_log`` and
  ``summarise_corners``. (At least ``run_ocean`` and ``bo_step`` per round
  if it never reads a log.) No model is in the loop: its turns are counted,
  not timed.
* as a mission: ``mission.Mission``, the class the mission tools run, on a
  thread of its own (``mission.launch``), with a runner that runs a round's
  simulations on a thread while the mission polls it on its own schedule, as
  it polls an OCEAN log. Tool calls: ``mission_start`` and one
  ``mission_status`` that waits.

Recorded per seed: rounds, simulations, every point simulated in order (the
two ways must choose the same points), the proposal and whether it meets the
spec at every corner, wall time, simulation time, and for the mission its
polls and how long each round waited between its last simulation ending and
the mission reading it.

Then a checkpoint: a spec no 5T OTA meets inside these bounds (gain at least
70 dB) with a budget of 24 simulations; the mission stops at the budget, goes
on with 24 more when told, stops at the budget again, and is stopped.

What it is not: on Virtuoso a round is an OCEAN script, and each poll is a
read of its log over a channel, which costs time; here a poll is free and the
runner calls ngspice itself, so the mission's overhead measured here is its
own scheduling, not a channel's.

    export SKY130_PDK=<dir>/sky130A          # see benchmark/design/sky130.py
    python3 benchmark/tasks/missions.py [seeds] [cores: a count or a list like 0,1,2,3]
"""

from __future__ import annotations

import json
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "benchmark" / "design"))
sys.path.insert(0, str(ROOT / "server" / "src"))

import sky130 as sk  # noqa: E402
from sky130_compare import LOOP_POINTS, Simulator, environment  # noqa: E402
from bifrost_mcp import mission  # noqa: E402
from bifrost_mcp.bayesopt import BayesOpt  # noqa: E402
from bifrost_mcp.corners import summarise_corners  # noqa: E402
from bifrost_mcp.ocean import SimRow, SimTable  # noqa: E402
from bifrost_mcp.optimiser import make_variables, vet_objective  # noqa: E402

CIRCUIT = "ota_5t"
BUDGET = 200
BATCH = 4
CORNERS = ("tt", "ss", "ff", "sf", "fs")
TEMPS = (-40.0, 27.0, 125.0)
IMPOSSIBLE = {"dc_gain_db": {"min": 70}, "ugbw_hz": {"min": 50e6},
              "phase_margin_deg": {"min": 60}}
CHECKPOINT_BUDGET = 24
OUT = ROOT / "benchmark" / "results" / "missions.json"


def at_temp(circuit: dict, temp: float) -> dict:
    """The circuit at another temperature (its netlist says .temp 27)."""
    base = circuit["netlist"]

    def netlist(v, include, points, options):
        text = base(v, include, points, options)
        if text.count("\n.temp 27\n") != 1:
            raise RuntimeError("the netlist does not set .temp 27 once")
        return text.replace("\n.temp 27\n", f"\n.temp {temp:g}\n")

    return {**circuit, "netlist": netlist}


def rows_of(cands, outs) -> list[SimRow]:
    return [SimRow(c.label, "ok" if m is not None else "failed", metrics=m or {})
            for c, (m, _) in zip(cands, outs)]


def run_corners(sim: Simulator, circuit: dict, pdk: Path, values: dict) -> SimTable:
    """The point at every corner, one ngspice per core, as one table."""
    jobs = []
    for corner in CORNERS:
        include = sk.slim_include(pdk, corner)
        for temp in TEMPS:
            jobs.append((corner, temp, sim.pool.submit(
                sim._one, at_temp(circuit, temp), values, include, LOOP_POINTS, "")))
    rows = []
    for corner, temp, job in jobs:
        metrics, _ = job.result()
        rows.append(SimRow(f"{corner}_{temp:g}", "ok" if metrics is not None else "failed",
                           metrics=metrics or {},
                           extra={"process": corner, "temp": f"{temp:g}"}))
    return SimTable(bench=CIRCUIT, rows=rows, complete=True)


def make_bo(circuit: dict, seed: int, name: str, spec: dict | None = None,
            budget: int = BUDGET) -> BayesOpt:
    return BayesOpt(name=name, bench=CIRCUIT, variables=make_variables(circuit["variables"]),
                    spec=dict(spec or circuit["spec"]),
                    objective=vet_objective(circuit["objective"]),
                    max_sims=budget, batch=BATCH, seed=seed)


def by_hand(circuit: dict, sim: Simulator, pdk: Path, seed: int) -> dict:
    include = sk.slim_include(pdk)
    bo = make_bo(circuit, seed, "hand")
    points, rounds, sim_s = [], 0, 0.0
    started = time.monotonic()
    while True:
        cands = bo.next_batch()
        if not cands:
            break
        rounds += 1
        points.extend(dict(c.values) for c in cands)
        t0 = time.monotonic()
        outs = sim.run(circuit, [c.values for c in cands], include)
        sim_s += time.monotonic() - t0
        bo.take(SimTable(bench=CIRCUIT, rows=rows_of(cands, outs), complete=True))
    sizing_s = time.monotonic() - started
    best = bo.best
    t0 = time.monotonic()
    corners = summarise_corners(run_corners(sim, circuit, pdk, dict(best.values)),
                                circuit["spec"])
    corner_s = time.monotonic() - t0
    return {"rounds": rounds, "simulations": bo.sims, "stopped": bo.reason,
            "points": points, "best": best.as_dict(),
            "meets_spec": bool(bo.result().get("meets_spec")),
            "corners_pass": corners["pass"], "corners_headline": corners["headline"],
            "seconds_wall": round(sizing_s + corner_s, 3),
            "seconds_sizing": round(sizing_s, 3), "seconds_simulation": round(sim_s, 3),
            "seconds_corners": round(corner_s, 3),
            "tool_calls": 1 + 3 * rounds + 4, "tool_calls_least": 1 + 2 * rounds + 3}


class NgspiceRounds:
    """A mission's runner over ngspice.

    A round's simulations run on the cores, on a thread of their own, while
    the mission polls the round on its own schedule; a poll here only asks
    whether the thread has finished."""

    def __init__(self, circuit: dict, sim: Simulator, pdk: Path) -> None:
        self.circuit, self.sim, self.pdk = circuit, sim, pdk
        self.include = sk.slim_include(pdk)
        self.worker = ThreadPoolExecutor(1)
        self.rounds: list[dict] = []
        self.points: list[dict] = []

    def _size(self, entry: dict) -> list[SimRow]:
        t0 = time.monotonic()
        outs = self.sim.run(self.circuit, [c.values for c in entry["cands"]], self.include)
        entry["finished_at"] = time.monotonic()
        entry["seconds"] = entry["finished_at"] - t0
        return rows_of(entry["cands"], outs)

    def _verify(self, entry: dict) -> SimTable:
        t0 = time.monotonic()
        table = run_corners(self.sim, self.circuit, self.pdk, entry["values"])
        entry["finished_at"] = time.monotonic()
        entry["seconds"] = entry["finished_at"] - t0
        return table

    def submit(self, label, candidates):
        entry = {"label": label, "kind": "size", "cands": list(candidates), "polls": 0}
        self.points.extend(dict(c.values) for c in entry["cands"])
        entry["future"] = self.worker.submit(self._size, entry)
        self.rounds.append(entry)
        return entry

    def submit_verify(self, label, values):
        entry = {"label": label, "kind": "verify", "values": dict(values), "polls": 0}
        entry["future"] = self.worker.submit(self._verify, entry)
        self.rounds.append(entry)
        return entry

    def poll(self, entry) -> mission.Poll:
        entry["polls"] += 1
        return mission.Poll(entry["future"].done())

    def collect(self, entry) -> SimTable:
        out = entry["future"].result()
        entry["collected_at"] = time.monotonic()
        if entry["kind"] == "verify":
            return out
        return SimTable(bench=CIRCUIT, rows=out, complete=True)


def as_mission(circuit: dict, sim: Simulator, pdk: Path, seed: int) -> dict:
    runner = NgspiceRounds(circuit, sim, pdk)
    budget = mission.Budget(sims=BUDGET, minutes=mission.MAX_MINUTES)
    sizing = mission.make_sizing("bayes", name="m", bench=CIRCUIT,
                                 variables=circuit["variables"], spec=circuit["spec"],
                                 objective=circuit["objective"], budget=budget,
                                 batch=BATCH, seed=seed)
    m = mission.Mission("m", sizing, circuit["spec"], budget, runner, verify=True)
    started = time.monotonic()
    m.start()
    mission.launch(m)
    if not m.wait(3600):
        raise RuntimeError("the mission did not end within an hour")
    wall = time.monotonic() - started
    out = m.status(events=0)
    sizing_rounds = [r for r in runner.rounds if r["kind"] == "size"]
    waited = [r["collected_at"] - r["finished_at"] for r in runner.rounds]
    return {"state": out["state"], "outcome": out["outcome"], "reason": out["reason"],
            "rounds": out["spent"]["rounds"], "simulations": out["spent"]["sims"],
            "points": runner.points, "best": out["result"]["best"],
            "meets_spec": bool(out["result"].get("meets_spec")),
            "corners_pass": bool(out.get("verification", {}).get("pass")),
            "corners_headline": out.get("verification", {}).get("headline"),
            "seconds_wall": round(wall, 3),
            "seconds_simulation": round(sum(r["seconds"] for r in sizing_rounds), 3),
            "seconds_corners": round(sum(r["seconds"] for r in runner.rounds
                                         if r["kind"] == "verify"), 3),
            "polls": sum(r["polls"] for r in runner.rounds),
            "polls_per_round": round(sum(r["polls"] for r in runner.rounds)
                                     / len(runner.rounds), 2),
            "seconds_waiting_to_be_read": round(sum(waited), 3),
            "waiting_per_round_s": [round(w, 3) for w in waited],
            "tool_calls": 2}


def checkpoint(circuit: dict, sim: Simulator, pdk: Path) -> dict:
    """A spec nothing meets: the budget checkpoint, going on, stopping."""
    runner = NgspiceRounds(circuit, sim, pdk)
    budget = mission.Budget(sims=CHECKPOINT_BUDGET, minutes=mission.MAX_MINUTES)
    sizing = mission.make_sizing("bayes", name="c", bench=CIRCUIT,
                                 variables=circuit["variables"], spec=IMPOSSIBLE,
                                 objective=circuit["objective"], budget=budget,
                                 batch=BATCH, seed=0)
    m = mission.Mission("c", sizing, IMPOSSIBLE, budget, runner)
    stops = []
    m.start()
    for more in (0, CHECKPOINT_BUDGET):
        if more:
            m.resume(more_sims=more)
        mission.launch(m)
        m.wait(3600)
        st = m.status(events=0)
        stops.append({"state": st["state"], "why": (st.get("question") or {}).get("why"),
                      "simulations": st["spent"]["sims"], "rounds": st["spent"]["rounds"],
                      "best_gain_db": st["best_so_far"]["metrics"].get("dc_gain_db"),
                      "best_meets_spec": st["best_so_far"]["meets_spec"]})
    m.stop()
    st = m.status(events=0)
    return {"spec": IMPOSSIBLE, "budget": CHECKPOINT_BUDGET, "stops": stops,
            "ended": st["state"], "reason": st["reason"],
            "tool_calls": 5, "tool_calls_note": "start, status, continue, status, stop"}


def same_points(a: list[dict], b: list[dict]) -> bool:
    return len(a) == len(b) and all(x == y for x, y in zip(a, b))


def main() -> None:
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    arg = sys.argv[2] if len(sys.argv) > 2 else "4"
    cores = [int(c) for c in arg.split(",")] if "," in arg else list(range(int(arg)))
    pdk = sk.pdk_dir()
    sim = Simulator(cores)
    circuit = sk.CIRCUITS[CIRCUIT]
    results = []
    for seed in range(seeds):
        hand = by_hand(circuit, sim, pdk, seed)
        miss = as_mission(circuit, sim, pdk, seed)
        same = same_points(hand["points"], miss["points"])
        results.append({"seed": seed, "same_points": same,
                        "same_proposal": hand["best"]["values"] == miss["best"]["values"],
                        "by_hand": {k: v for k, v in hand.items() if k != "points"},
                        "mission": {k: v for k, v in miss.items() if k != "points"}})
        print(f"seed {seed}: {hand['rounds']} rounds, {hand['simulations']} sims; "
              f"by hand {hand['seconds_wall']:.1f} s, mission {miss['seconds_wall']:.1f} s "
              f"(waiting {miss['seconds_waiting_to_be_read']:.1f} s, {miss['polls']} polls); "
              f"same points {same}; corners {miss['corners_pass']}", flush=True)
    stop = checkpoint(circuit, sim, pdk)
    print("checkpoint:", stop["stops"], stop["ended"], flush=True)

    def med(path):
        vals = [r[path[0]][path[1]] for r in results]
        return round(statistics.median(vals), 3)

    summary = {
        "seeds": seeds,
        "all_same_points": all(r["same_points"] for r in results),
        "all_same_proposal": all(r["same_proposal"] for r in results),
        "all_meet_spec": all(r["mission"]["meets_spec"] and r["by_hand"]["meets_spec"]
                             for r in results),
        "corners_pass": sum(r["mission"]["corners_pass"] for r in results),
        "median": {
            "rounds": med(("by_hand", "rounds")),
            "simulations": med(("by_hand", "simulations")),
            "by_hand_seconds": med(("by_hand", "seconds_wall")),
            "mission_seconds": med(("mission", "seconds_wall")),
            "mission_waiting_s": med(("mission", "seconds_waiting_to_be_read")),
            "mission_polls_per_round": med(("mission", "polls_per_round")),
            "by_hand_tool_calls": med(("by_hand", "tool_calls")),
            "by_hand_tool_calls_least": med(("by_hand", "tool_calls_least")),
            "mission_tool_calls": 2,
        },
    }
    payload = {"what": __doc__.split("\n\n")[0], "environment": environment(pdk, cores),
               "config": {"circuit": CIRCUIT, "budget": BUDGET, "batch": BATCH,
                          "corners": list(CORNERS), "temps": list(TEMPS),
                          # The poll schedule's constants, whichever mission.py ran.
                          **{k.lower(): v for k, v in vars(mission).items()
                             if k.startswith("POLL_")}},
               "summary": summary, "seeds": results, "checkpoint": stop}
    OUT.write_text(json.dumps(payload, indent=1) + "\n")
    print(json.dumps(summary, indent=1))


if __name__ == "__main__":
    main()
