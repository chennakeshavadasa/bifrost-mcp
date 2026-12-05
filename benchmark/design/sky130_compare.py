"""Pattern search against Bayesian optimisation, on SKY130 with ngspice.

The same two optimisers as ``compare.py`` (``optimiser.Optimisation`` and
``bayesopt.BayesOpt``, the classes the server's tools run), driven the same
way: a round of candidates, a results table back, the next round. Here every
evaluation is an ngspice simulation of a circuit built from SKY130 devices
(see ``sky130.py``); the candidates of a round run in parallel, one ngspice
per core, pinned to it.

Per trial it records the simulations and rounds until the first design that
meets the spec, the lowest power that meets it within the budget, the gap to
the lowest any run found, and the wall-clock time, split into simulation and
the optimiser's own computation. Every final proposal is then re-simulated
independently: the whole SKY130 library instead of the slim include, four
times as many AC points and tighter tolerances. The results say whether each
spec claim survives that, and how far each number moved.

Starts: the designer's start, then random starts (log-uniform within the
bounds) that produce every number the spec needs; the pattern search refuses
a start that does not, as the server does. Both methods get the same starts
and the same budget.

What it is not: the server runs its rounds through OCEAN on Virtuoso; here
the harness calls ngspice itself, so the times are the optimisers' and the
simulator's, without any channel or job-submission overhead.

    export SKY130_PDK=<dir>/sky130A          # see sky130.py
    python3 benchmark/design/sky130_compare.py [trials] [cores: a count or a list like 2,3]
"""

from __future__ import annotations

import json
import math
import os
import platform
import queue
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "server" / "src"))

import sky130 as sk  # noqa: E402
from bifrost_mcp.bayesopt import BayesOpt  # noqa: E402
from bifrost_mcp.ocean import SimRow, SimTable  # noqa: E402
from bifrost_mcp.optimiser import EPS, Optimisation, make_variables, score  # noqa: E402

LOOP_POINTS = 50       # AC points per decade inside the optimisation loop
CHECK_POINTS = 200     # ... and in the independent re-simulation
CHECK_OPTIONS = ".options reltol=1e-5 abstol=1e-14 vntol=1e-8"
BUDGET = 200           # simulations per trial, the same for both methods
POLISH = 300           # simulations of the pattern search that polishes the reference
METHODS = ("pattern_search", "bayesian")
OUT = ROOT / "benchmark" / "results" / "design_sky130.json"


def _g(x: float | None, digits: int = 6) -> float | None:
    return None if x is None else float(f"{x:.{digits}g}")


class Simulator:
    """Runs a round's points in parallel, one ngspice per core."""

    def __init__(self, cores: list[int]):
        self.cores = cores
        self.free: queue.Queue[int] = queue.Queue()
        for c in cores:
            self.free.put(c)
        self.pool = ThreadPoolExecutor(len(cores))

    def _one(self, circuit, values, include, points, options):
        core = self.free.get()
        try:
            return sk.simulate(circuit, values, include, points=points,
                               options=options, core=core)
        finally:
            self.free.put(core)

    def run(self, circuit: dict, points: list[dict], include: list[str], *,
            ac_points: int = LOOP_POINTS, options: str = "") -> list[tuple]:
        jobs = [self.pool.submit(self._one, circuit, v, include, ac_points, options)
                for v in points]
        return [j.result() for j in jobs]


def _meets(s: tuple | None) -> bool:
    return s is not None and s[0] <= EPS


def starts(circuit: dict, n: int, sim: Simulator, include: list[str],
           seed: int = 7) -> tuple[list[dict], int]:
    """The designer's start, then random starts that produce every number."""
    rng = np.random.default_rng(seed)
    out = [{"values": {k: v["start"] for k, v in circuit["variables"].items()},
            "kind": "designer"}]
    drawn = needed = 0
    while len(out) < n:
        batch = []
        for _ in range(len(sim.cores)):
            point = {}
            for k, v in circuit["variables"].items():
                u = rng.random()
                x = math.exp(math.log(v["min"]) + u * math.log(v["max"] / v["min"]))
                point[k] = min(v["max"], max(v["min"], float(f"{x:.6g}")))
            batch.append(point)
        for point, (metrics, _) in zip(batch, sim.run(circuit, batch, include)):
            drawn += 1
            usable = metrics is not None and score(
                metrics, circuit["spec"], circuit["objective"]) is not None
            if usable and len(out) < n:
                out.append({"values": point, "kind": "random", "draw": drawn})
                needed = drawn
    return out, needed


def drive(opt, next_round, circuit: dict, include: list[str], sim: Simulator,
          budget: int) -> tuple[list[dict], int, dict]:
    """Run an optimiser to the end; one trace entry per simulation, in order.

    A round is never cut short (in the server it is one script), so the
    pattern search's last round can pass the budget."""
    trace: list[dict] = []
    rounds = 0
    clock = {"simulation": 0.0, "optimiser": 0.0, "simulator_cpu": 0.0}
    while len(trace) < budget:
        t0 = time.monotonic()
        cands = next_round()
        clock["optimiser"] += time.monotonic() - t0
        if not cands:
            break
        rounds += 1
        t0 = time.monotonic()
        outs = sim.run(circuit, [c.values for c in cands], include)
        clock["simulation"] += time.monotonic() - t0
        rows = []
        for c, (metrics, seconds) in zip(cands, outs):
            clock["simulator_cpu"] += seconds
            rows.append(SimRow(c.label, "ok" if metrics is not None else "failed",
                               metrics=metrics or {}))
        t0 = time.monotonic()
        opt.take(SimTable(bench=circuit["name"], rows=rows, complete=True))
        clock["optimiser"] += time.monotonic() - t0
        for c in cands:
            trace.append({"values": dict(c.values), "metrics": dict(c.metrics or {}),
                          "score": c.score, "round": rounds})
    return trace, rounds, clock


def summarise(trace: list[dict], reference: float) -> dict:
    """Power is minimised: the best that meets the spec after each simulation."""
    best, first, first_round, within, curve = None, None, None, {}, []
    for i, t in enumerate(trace, 1):
        if _meets(t["score"]):
            value = t["metrics"]["power_w"]
            if best is None or value < best:
                best = value
            if first is None:
                first, first_round = i, t["round"]
        curve.append(_g(best))
        for pct in (10, 5, 2, 1):
            if pct not in within and best is not None and \
                    best - reference <= pct / 100 * abs(reference):
                within[pct] = i
    return {"simulations": len(trace), "rounds": trace[-1]["round"] if trace else 0,
            "first_meets_spec_at": first, "first_meets_spec_round": first_round,
            "best_power_w": _g(best),
            "gap_pct": None if best is None else round(100 * (best - reference) / reference, 3),
            **{f"within_{p}pct_at": within.get(p) for p in (10, 5, 2, 1)},
            "curve": curve}


def _margins(metrics: dict, spec: dict) -> dict:
    out = {}
    for m, lim in spec.items():
        v = metrics.get(m)
        if v is None:
            out[m] = None
            continue
        for key, sign in (("min", 1.0), ("max", -1.0)):
            if lim.get(key) is not None:
                out[m] = _g(sign * (v - lim[key]) / (abs(lim[key]) or 1.0), 4)
    return out


def check(circuit: dict, designs: list[dict], sim: Simulator, pdk: Path) -> list[dict]:
    """Re-simulate each design independently and compare with the loop's numbers."""
    outs = sim.run(circuit, [d["values"] for d in designs], sk.full_include(pdk),
                   ac_points=CHECK_POINTS, options=CHECK_OPTIONS)
    keys = [*circuit["spec"], circuit["objective"]["metric"]]
    res = []
    for d, (metrics, seconds) in zip(designs, outs):
        loop = d["metrics"]
        s_loop = score(loop, circuit["spec"], circuit["objective"])
        if metrics is None:
            res.append({"ran": False, "meets_in_loop": _meets(s_loop),
                        "meets_on_check": False, "seconds": round(seconds, 2)})
            continue
        s_check = score(metrics, circuit["spec"], circuit["objective"])
        moved = {}
        for k in keys:
            a, b = loop.get(k), metrics.get(k)
            moved[k] = None if a is None or b is None or a == 0 else _g(100 * (b - a) / abs(a), 3)
        res.append({"ran": True, "meets_in_loop": _meets(s_loop),
                    "meets_on_check": _meets(s_check),
                    "metrics": {k: _g(v) for k, v in metrics.items()},
                    "change_pct": moved,
                    "margins_in_loop": _margins(loop, circuit["spec"]),
                    "margins_on_check": _margins(metrics, circuit["spec"]),
                    "seconds": round(seconds, 2)})
    return res


def _optimiser(method: str, circuit: dict, start: dict, seed: int):
    variables = make_variables({n: {**v, "start": start[n]}
                                for n, v in circuit["variables"].items()})
    if method == "pattern_search":
        opt = Optimisation(name="hj", bench=circuit["name"], variables=variables,
                           spec=circuit["spec"], objective=circuit["objective"],
                           max_rounds=1000)
        return opt, opt.next_round
    opt = BayesOpt(name="bo", bench=circuit["name"], variables=variables,
                   spec=circuit["spec"], objective=circuit["objective"],
                   max_sims=BUDGET, batch=4, seed=seed)
    return opt, opt.next_batch


def _design(c) -> dict | None:
    if c is None:
        return None
    return {"values": {k: _g(v) for k, v in c.values.items()},
            "metrics": {k: _g(v) for k, v in (c.metrics or {}).items()}}


def run(key: str, trials: int, sim: Simulator, pdk: Path) -> dict:
    circuit = {**sk.CIRCUITS[key], "name": key}
    include = sk.slim_include(pdk)
    start_list, drawn = starts(circuit, trials, sim, include)
    print(f"{key}: {len(start_list) - 1} random starts kept of {drawn} drawn", flush=True)
    raw: dict[str, list[dict]] = {m: [] for m in METHODS}
    for k, st in enumerate(start_list):
        for method in METHODS:
            opt, nxt = _optimiser(method, circuit, st["values"], seed=k)
            t0 = time.monotonic()
            trace, rounds, clock = drive(opt, nxt, circuit, include, sim, BUDGET)
            wall = time.monotonic() - t0
            best = opt.best
            raw[method].append({"trace": trace, "rounds": rounds, "clock": clock,
                                "wall": wall, "stopped": opt.reason, "best": best})
            feas = [t["metrics"]["power_w"] for t in trace if _meets(t["score"])]
            print(f"{key} trial {k} {method}: {len(trace)} sims, {rounds} rounds, "
                  f"best {min(feas) * 1e6 if feas else float('nan'):.2f} uW, "
                  f"{wall:.1f} s ({opt.reason})", flush=True)

    # The reference: the lowest power any run found, then polished.
    found = [(t["metrics"]["power_w"], m, k, t) for m in METHODS
             for k, r in enumerate(raw[m]) for t in r["trace"] if _meets(t["score"])]
    if not found:
        raise SystemExit(f"{key}: no run met the spec; no reference to measure against")
    value, m_best, k_best, t_best = min(found, key=lambda f: f[0])
    start = {n: min(v["max"], max(v["min"], t_best["values"][n]))
             for n, v in circuit["variables"].items()}
    polish, nxt = _optimiser("pattern_search", circuit, start, seed=0)
    polish.step = 1 / 16
    trace_p, _, _ = drive(polish, nxt, circuit, include, sim, POLISH)
    p_feas = [t for t in trace_p if _meets(t["score"])]
    p_best = min(p_feas, key=lambda t: t["metrics"]["power_w"]) if p_feas else None
    if p_best is not None and p_best["metrics"]["power_w"] < value:
        ref_t, ref_by = p_best, f"the polish ({len(trace_p)} simulations)"
    else:
        ref_t, ref_by = t_best, f"{m_best} trial {k_best}"
    reference = ref_t["metrics"]["power_w"]
    print(f"{key}: reference {reference * 1e6:.3f} uW from {ref_by}", flush=True)

    # Independent re-simulation of every final proposal and of the reference.
    designs = [_design(r["best"]) for m in METHODS for r in raw[m]]
    ref_design = {"values": {k: _g(v) for k, v in ref_t["values"].items()},
                  "metrics": {k: _g(v) for k, v in ref_t["metrics"].items()}}
    t0 = time.monotonic()
    checks = check(circuit, [d for d in designs if d] + [ref_design], sim, pdk)
    print(f"{key}: {len(checks)} independent re-simulations in "
          f"{time.monotonic() - t0:.0f} s", flush=True)
    ref_check = checks.pop()
    it = iter(checks)

    results: dict[str, list[dict]] = {m: [] for m in METHODS}
    for m in METHODS:
        for k, r in enumerate(raw[m]):
            s = summarise(r["trace"], reference)
            d = _design(r["best"])
            stopped = r["stopped"] or f"the harness's budget of {BUDGET} simulations"
            s.update(start=start_list[k]["kind"], stopped=stopped,
                     seconds_wall=round(r["wall"], 2),
                     seconds_simulation=round(r["clock"]["simulation"], 2),
                     seconds_optimiser=round(r["clock"]["optimiser"], 2),
                     simulator_cpu_seconds=round(r["clock"]["simulator_cpu"], 2),
                     proposal=d, check=next(it) if d else None)
            results[m].append(s)
    netlist = circuit["netlist"](start_list[0]["values"], include, LOOP_POINTS, "")
    return {"circuit": key, "title": circuit["title"], "load": circuit["load"],
            "variables": circuit["variables"], "spec": circuit["spec"],
            "objective": circuit["objective"], "budget": BUDGET, "trials": trials,
            "starts": [{**s, "values": {k: _g(v) for k, v in s["values"].items()}}
                       for s in start_list],
            "random_starts_drawn": drawn,
            "reference": {"value": reference, "found_by": ref_by,
                          "how": ("the lowest power that met the spec in any run, then a "
                                  f"pattern search from it with a first step of 1/16 "
                                  f"({POLISH} simulations at most); not a proven optimum"),
                          "design": ref_design, "check": ref_check},
            "netlist_at_start": netlist.replace(str(pdk), "$SKY130_PDK"),
            "results": results}


def environment(pdk: Path, cores: list[int]) -> dict:
    def out(cmd):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                                  check=False).stdout
        except (OSError, subprocess.SubprocessError):
            return ""
    version = next((ln.strip("* ").strip() for ln in out(["ngspice", "-v"]).splitlines()
                    if "ngspice-" in ln), "unknown")
    sources = (pdk / "SOURCES").read_text().split() if (pdk / "SOURCES").exists() else []
    return {"when": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "commit": out(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"]).strip(),
            "python": platform.python_version(), "numpy": np.__version__,
            "machine": platform.machine(), "cpus": os.cpu_count(),
            "cores_used": len(cores), "cores": cores, "simulator": version,
            "pdk": "SKY130 (sky130A)" + (f", {sources[0]} {sources[1]}" if len(sources) > 1 else ""),
            "devices": [sk.NFET, sk.PFET], "corner": "tt", "temperature_c": 27,
            "supply_v": sk.VDD, "note": os.environ.get("BENCH_NOTE", "")}


def main() -> None:
    trials = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    arg = sys.argv[2] if len(sys.argv) > 2 else str(min(4, os.cpu_count() or 1))
    # A count (the first n cores) or a list of cores ("2,3").
    cores = [int(c) for c in arg.split(",")] if "," in arg else list(range(int(arg)))
    which = sys.argv[3].split(",") if len(sys.argv) > 3 else ["ota_5t", "two_stage"]
    pdk = sk.pdk_dir()
    sim = Simulator(cores)
    out = {"what": ("ngspice simulations of circuits built from SKY130 devices; the "
                    "optimisers are the server's own classes, driven by this harness"),
           "environment": environment(pdk, cores),
           "loop": {"models": "the typical-corner files for the two devices (slim include)",
                    "ac_points_per_decade": LOOP_POINTS},
           "check": {"models": "the whole library (.lib sky130.lib.spice tt)",
                     "ac_points_per_decade": CHECK_POINTS, "options": CHECK_OPTIONS},
           "complete": False, "circuits": []}
    for key in which:
        out["circuits"].append(run(key, trials, sim, pdk))
        OUT.write_text(json.dumps(out, indent=1) + "\n")   # a long run is never all lost
    out["complete"] = True
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
