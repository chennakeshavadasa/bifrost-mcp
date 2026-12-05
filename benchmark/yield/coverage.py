"""High-sigma estimates against exact failure rates, over many seeds.

Each case is a formula of the standard normal variation xi with a failure
probability known exactly. For every seed the full run (explore, find the
failure points, importance-sample) is repeated, and the result is compared
with the truth: how often the 95 % interval covers it, the error of the
estimate, and the simulations used. The plain Monte Carlo figure is
computed, not run: the samples a plain run needs for the same 95 %
half-width, (1.96 / 0.1)^2 (1 - p) / p.

    PYTHONPATH=server/src python3 benchmark/yield/coverage.py [seeds]
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import numpy as np
from bifrost_mcp.highsigma import HighSigma, make_variations
from bifrost_mcp.ocean import SimRow, SimTable

A = np.array([1.0, 2.0, -1.0]) / math.sqrt(6.0)
VARS = {f"x{i}": {"nominal": 0.0, "sigma": 1.0} for i in range(3)}


def tail(z: float) -> float:
    return 0.5 * math.erfc(z / math.sqrt(2))


def curved_truth(beta: float, c: float) -> float:
    t = np.linspace(-12, 12, 40001)
    inner = np.vectorize(tail)(beta - c * t * t)
    return float(np.sum(np.exp(-t * t / 2) / math.sqrt(2 * math.pi) * inner) * (t[1] - t[0]))


CASES = [
    ("plane at 5 sigma", lambda x: {"m": float(A @ x)}, {"m": {"max": 5.0}}, tail(5.0)),
    ("plane at 6 sigma", lambda x: {"m": float(A @ x)}, {"m": {"max": 6.0}}, tail(6.0)),
    ("slab, two regions at 5 sigma", lambda x: {"m": float(A @ x)},
     {"m": {"min": -5.0, "max": 5.0}}, 2 * tail(5.0)),
    ("curved, x0 + 0.1 x1^2 > 6", lambda x: {"m": float(x[0] + 0.1 * x[1] ** 2)},
     {"m": {"max": 6.0}}, curved_truth(6.0, 0.1)),
]


def run(model, spec, seed: int) -> dict:
    hs = HighSigma("bench", "formula", make_variations(VARS), spec, seed=seed)
    while True:
        cands = hs.next_batch()
        if not cands:
            return hs.result()
        rows = [SimRow(c.label, "ok", metrics=model(np.array([c.values[f"x{i}"]
                                                              for i in range(3)])))
                for c in cands]
        hs.take(SimTable(rows=rows, complete=True))


def main() -> None:
    seeds = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    out = {"what": ("full high-sigma runs on formulas with exact failure rates; "
                    "the plain Monte Carlo count is computed, not run"),
           "seeds": seeds, "cases": []}
    for name, model, spec, truth in CASES:
        t0 = time.time()
        results = [run(model, spec, s) for s in range(seeds)]
        errs = [r["failure_probability"] / truth - 1 for r in results]
        covered = sum(r["ci95"][0] <= truth <= r["ci95"][1] for r in results)
        sims = [r["simulations"] for r in results]
        entry = {"case": name, "truth": truth, "truth_sigma": _sigma(truth),
                 "interval_covers_truth": f"{covered}/{seeds}",
                 "error_mean_pct": 100 * float(np.mean(errs)),
                 "error_rms_pct": 100 * float(np.sqrt(np.mean(np.square(errs)))),
                 "error_max_pct": 100 * float(np.max(np.abs(errs))),
                 "simulations_min": min(sims), "simulations_max": max(sims),
                 "simulations_median": float(np.median(sims)),
                 "exploring_runs_median": float(np.median([r["exploring_runs"]
                                                           for r in results])),
                 "regions": sorted({len(r["regions"]) for r in results}),
                 "plain_monte_carlo_for_10pct": (1.96 / 0.1) ** 2 * (1 - truth) / truth,
                 "seconds": round(time.time() - t0, 1),
                 "runs": [{"seed": s, "estimate": r["failure_probability"],
                           "ci95": r["ci95"], "simulations": r["simulations"],
                           "regions": len(r["regions"]), "verdict": r["verdict"]}
                          for s, r in enumerate(results)]}
        out["cases"].append(entry)
        print(f"{name}: covers {entry['interval_covers_truth']}, error rms "
              f"{entry['error_rms_pct']:.1f}% (max {entry['error_max_pct']:.1f}%), "
              f"{entry['simulations_min']}-{entry['simulations_max']} simulations; "
              f"plain MC ~{entry['plain_monte_carlo_for_10pct']:.2g}")
    path = Path(__file__).resolve().parents[1] / "results" / "highsigma.json"
    path.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {path}")


def _sigma(p: float) -> float:
    from statistics import NormalDist
    return -NormalDist().inv_cdf(p)


if __name__ == "__main__":
    main()
