"""Pattern search against Bayesian optimisation, on circuits with known answers.

Both optimisers are the ones the server runs (``optimiser.Optimisation`` and
``bayesopt.BayesOpt``), driven exactly as the tools drive them: a round of
candidates, a results table back, the next round. The only difference is
that the "simulator" is an analytic model, so every number here is an
evaluation count on that model, not a simulation time.

    python3 benchmark/design/compare.py            # writes benchmark/results/optimisers.json
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "server" / "src"))

from bifrost_mcp.bayesopt import BayesOpt
from bifrost_mcp.ocean import SimRow, SimTable
from bifrost_mcp.optimiser import Optimisation, make_variables
from circuits import CIRCUITS, reference_optimum, refine


def simulate(circuit: dict, values: dict) -> dict:
    return {k: float(v) for k, v in circuit["model"](**values).items()}


def drive(opt, circuit: dict, next_round, budget: int) -> list[dict]:
    """Run an optimiser to the end; one entry per evaluation, in order."""
    trace: list[dict] = []
    while len(trace) < budget:
        cands = next_round()
        if not cands:
            break
        rows = [SimRow(c.label, "ok", metrics=simulate(circuit, c.values)) for c in cands]
        opt.take(SimTable(bench=circuit["name"], rows=rows, complete=True))
        for c in cands:
            trace.append({"values": c.values, "metrics": c.metrics, "score": c.score})
    return trace


def summarise(trace: list[dict], circuit: dict, reference: float) -> dict:
    goal = circuit["objective"]["goal"]
    sign = 1.0 if goal == "min" else -1.0
    best, first_feasible, within = None, None, {}
    curve = []
    for i, t in enumerate(trace, 1):
        feasible = t["score"] is not None and t["score"][0] <= 1e-9
        if feasible:
            value = t["metrics"][circuit["objective"]["metric"]]
            if best is None or sign * value < sign * best:
                best = value
            if first_feasible is None:
                first_feasible = i
        curve.append(best)
        for pct in (10, 5, 2):
            if pct not in within and best is not None and \
                    sign * (best - reference) <= pct / 100 * abs(reference):
                within[pct] = i
    return {"evaluations": len(trace), "first_meets_spec_at": first_feasible,
            "best": best, "gap_pct": None if best is None else
            round(100 * sign * (best - reference) / abs(reference), 3),
            "within_10pct_at": within.get(10), "within_5pct_at": within.get(5),
            "within_2pct_at": within.get(2), "curve": curve}


def starts(circuit: dict, n: int, seed: int) -> list[dict]:
    """The given start, then random starts inside the bounds (log-uniform)."""
    rng = np.random.default_rng(seed)
    out = [{k: v["start"] for k, v in circuit["variables"].items()}]
    for _ in range(n - 1):
        point = {}
        for k, v in circuit["variables"].items():
            u = rng.random()
            point[k] = float(np.exp(np.log(v["min"]) + u * (np.log(v["max"]) - np.log(v["min"]))))
        out.append(point)
    return out


def run(circuit: dict, *, trials: int, budget: int, grid: int) -> dict:
    ref = reference_optimum(circuit, grid)
    polished = refine(circuit, ref["at"])
    reference = circuit.get("known_optimum", polished["value"])
    results = {"pattern_search": [], "bayesian": []}
    for k, start in enumerate(starts(circuit, trials, seed=7)):
        spec_vars = {n: {**v, "start": start[n]} for n, v in circuit["variables"].items()}
        hj = Optimisation(name="hj", bench=circuit["name"],
                          variables=make_variables(spec_vars), spec=circuit["spec"],
                          objective=circuit["objective"], max_rounds=200)
        t0 = time.time()
        trace = drive(hj, circuit, hj.next_round, budget)
        s = summarise(trace, circuit, reference)
        s.update(seconds=round(time.time() - t0, 2), stopped=hj.reason)
        results["pattern_search"].append(s)

        bo = BayesOpt(name="bo", bench=circuit["name"], variables=make_variables(spec_vars),
                      spec=circuit["spec"], objective=circuit["objective"],
                      max_sims=budget, batch=4, seed=k)
        t0 = time.time()
        trace = drive(bo, circuit, bo.next_batch, budget)
        s = summarise(trace, circuit, reference)
        s.update(seconds=round(time.time() - t0, 2), stopped=bo.reason)
        results["bayesian"].append(s)
        print(f"{circuit['name']} trial {k}: HJ {results['pattern_search'][-1]['gap_pct']}% "
              f"in {results['pattern_search'][-1]['evaluations']}, "
              f"BO {results['bayesian'][-1]['gap_pct']}% in {results['bayesian'][-1]['evaluations']}",
              flush=True)
    return {"circuit": circuit["name"], "variables": circuit["variables"],
            "spec": circuit["spec"], "objective": circuit["objective"],
            "reference": {"value": reference,
                          "how": ("known analytically" if "known_optimum" in circuit
                                  else polished["method"]),
                          "grid": ref, "refined": polished},
            "budget": budget, "trials": trials, "results": results}


def main() -> None:
    trials = int(sys.argv[1]) if len(sys.argv) > 1 else 10
    out = {"what": "evaluations of an analytic circuit model, not simulations",
           "circuits": [run(CIRCUITS["ota_5t"], trials=trials, budget=120, grid=160),
                        run(CIRCUITS["two_stage"], trials=trials, budget=200, grid=13)]}
    path = HERE.parents[0] / "results" / "optimisers.json"
    path.write_text(json.dumps(out, indent=1))
    print(f"wrote {path}")


if __name__ == "__main__":
    main()
