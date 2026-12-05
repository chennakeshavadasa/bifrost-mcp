"""Turn the benchmark's result files into CSV, charts and REPORT.md.

Every number in the report is read from benchmark/results/*.json here, so
the prose cannot drift from the data. Nothing is measured in this script.

    python3 benchmark/summarise.py
"""

from __future__ import annotations

import csv
import json
import math
import statistics as st
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
FIGURES = HERE / "figures"

NAMES = {"pattern_search": "Pattern search (optimise_*)",
         "bayesian": "Bayesian optimisation (bo_*)"}
CIRCUIT_NAMES = {"ota_5t": "5T OTA, 3 variables", "two_stage": "Two-stage OTA, 6 variables"}
COLOURS = {"pattern_search": "#a65e1a", "bayesian": "#1f4e79"}
FONT = "font-family='Helvetica, Arial, sans-serif'"


# ----------------------------------------------------------------- helpers
def _pct(values, q):
    values = sorted(values)
    if not values:
        return math.nan
    k = (len(values) - 1) * q
    lo, hi = math.floor(k), math.ceil(k)
    return values[lo] + (values[hi] - values[lo]) * (k - lo)


def _fmt(x, digits=3):
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "-"
    if isinstance(x, int):
        return f"{x:,}"
    return f"{x:.{digits}g}"


def _gap_curves(circuit: dict, method: str) -> list[list[float]]:
    """Gap to the optimum (%) after each evaluation, held after a trial stops."""
    ref = circuit["reference"]["value"]
    out = []
    for t in circuit["results"][method]:
        gaps = [math.inf if v is None else 100 * (v / ref - 1) for v in t["curve"]]
        gaps += [gaps[-1]] * (circuit["budget"] - len(gaps))
        out.append(gaps[:circuit["budget"]])
    return out


# ------------------------------------------------------------- optimisers
def optimiser_rows(data: dict) -> list[dict]:
    rows = []
    for c in data["circuits"]:
        for method, trials in c["results"].items():
            for k, t in enumerate(trials):
                rows.append({"circuit": c["circuit"], "method": method, "trial": k,
                             "start": "designer" if k == 0 else "random",
                             "evaluations": t["evaluations"],
                             "first_meets_spec_at": t["first_meets_spec_at"],
                             "best_objective": t["best"], "gap_pct": t["gap_pct"],
                             "within_5pct_at": t["within_5pct_at"],
                             "within_2pct_at": t["within_2pct_at"],
                             "stopped": t["stopped"] or "evaluation budget used",
                             "own_compute_s": t["seconds"]})
    return rows


def optimiser_table(data: dict) -> tuple[str, dict]:
    lines = [("| Circuit | Method | Simulations used, median (range) | First meets spec, "
              "median | Gap to optimum, median (worst) | Trials within 2 % | Own compute "
              "per simulation |"),
             "|---|---|---|---|---|---|---|"]
    facts: dict = {}
    for c in data["circuits"]:
        for method, trials in c["results"].items():
            ev = [t["evaluations"] for t in trials]
            gap = [t["gap_pct"] for t in trials]
            first = [t["first_meets_spec_at"] for t in trials
                     if t["first_meets_spec_at"] is not None]
            w2 = sum(t["within_2pct_at"] is not None for t in trials)
            ms = st.median([1000 * t["seconds"] / t["evaluations"] for t in trials])
            budget_stops = sum(not t["stopped"] for t in trials)
            facts[(c["circuit"], method)] = {
                "ev_med": st.median(ev), "ev_min": min(ev), "ev_max": max(ev),
                "gap_med": st.median(gap), "gap_max": max(gap), "w2": w2,
                "n": len(trials), "budget_stops": budget_stops, "ms": ms,
                "first_med": st.median(first) if first else None,
                "designer_gap": trials[0]["gap_pct"],
                "designer_ev": trials[0]["evaluations"]}
            f = facts[(c["circuit"], method)]
            lines.append(
                f"| {CIRCUIT_NAMES[c['circuit']]} | {NAMES[method]} | "
                f"{_fmt(f['ev_med'])} ({f['ev_min']} to {f['ev_max']}) | "
                f"{_fmt(f['first_med'])} | {f['gap_med']:.2f} % ({f['gap_max']:.2f} %) | "
                f"{w2} of {len(trials)} | {'under 1' if ms < 1 else f'{ms:.0f}'} ms |")
    return "\n".join(lines), facts


def optimiser_figure(data: dict, path: Path) -> None:
    W, H, pw, ph = 1000, 380, 400, 250
    lo_y, hi_y = math.log10(0.05), math.log10(2000)
    out = [(f"<svg xmlns='http://www.w3.org/2000/svg' width='{W}' height='{H}' "
            f"viewBox='0 0 {W} {H}' {FONT} font-size='13'>"),
           f"<rect width='{W}' height='{H}' fill='white'/>"]
    for p, c in enumerate(data["circuits"]):
        x0, y0 = 80 + p * (pw + 90), 40
        budget = c["budget"]

        def sx(e, x0=x0, budget=budget):
            return x0 + pw * e / budget

        def sy(g, y0=y0):
            g = min(max(g, 10 ** lo_y), 10 ** hi_y)
            return y0 + ph * (1 - (math.log10(g) - lo_y) / (hi_y - lo_y))

        out.append(f"<text x='{x0 + pw / 2}' y='{y0 - 14}' text-anchor='middle' "
                   f"font-weight='bold'>{CIRCUIT_NAMES[c['circuit']]}</text>")
        for g in (0.1, 1, 10, 100, 1000):
            y = sy(g)
            out.append(f"<line x1='{x0}' x2='{x0 + pw}' y1='{y:.1f}' y2='{y:.1f}' "
                       "stroke='#e3e3e3'/>")
            out.append(f"<text x='{x0 - 8}' y='{y + 4:.1f}' text-anchor='end'>{g:g}</text>")
        step = 20 if budget <= 120 else 40
        for e in range(0, budget + 1, step):
            out.append(f"<line x1='{sx(e):.1f}' x2='{sx(e):.1f}' y1='{y0 + ph}' "
                       f"y2='{y0 + ph + 5}' stroke='black'/>")
            out.append(f"<text x='{sx(e):.1f}' y='{y0 + ph + 20}' "
                       f"text-anchor='middle'>{e}</text>")
        out.append(f"<rect x='{x0}' y='{y0}' width='{pw}' height='{ph}' fill='none' "
                   "stroke='black'/>")
        out.append(f"<text x='{x0 + pw / 2}' y='{y0 + ph + 42}' text-anchor='middle'>"
                   "evaluations (each one simulation in a real run)</text>")
        out.append(f"<text transform='translate({x0 - 48},{y0 + ph / 2}) rotate(-90)' "
                   "text-anchor='middle'>gap to the optimum (%)</text>")
        for method in ("pattern_search", "bayesian"):
            curves = _gap_curves(c, method)
            col = COLOURS[method]
            q1 = [_pct([cv[e] for cv in curves], 0.25) for e in range(budget)]
            q3 = [_pct([cv[e] for cv in curves], 0.75) for e in range(budget)]
            med = [_pct([cv[e] for cv in curves], 0.5) for e in range(budget)]
            band = [(e + 1, a, b) for e, (a, b) in enumerate(zip(q1, q3))
                    if math.isfinite(a) and math.isfinite(b)]
            if band:
                pts = [f"{sx(e):.1f},{sy(b):.1f}" for e, _, b in band]
                pts += [f"{sx(e):.1f},{sy(a):.1f}" for e, a, _ in reversed(band)]
                out.append(f"<polygon points='{' '.join(pts)}' fill='{col}' "
                           "fill-opacity='0.14' stroke='none'/>")
            line = [f"{sx(e + 1):.1f},{sy(g):.1f}" for e, g in enumerate(med)
                    if math.isfinite(g)]
            if line:
                out.append(f"<polyline points='{' '.join(line)}' fill='none' "
                           f"stroke='{col}' stroke-width='2.2'/>")
    lx, ly = 80, H - 26
    for k, method in enumerate(("bayesian", "pattern_search")):
        x = lx + k * 330
        out.append(f"<line x1='{x}' x2='{x + 28}' y1='{ly}' y2='{ly}' "
                   f"stroke='{COLOURS[method]}' stroke-width='2.2'/>")
        out.append(f"<text x='{x + 36}' y='{ly + 4}'>{NAMES[method]}: median</text>")
    out.append(f"<text x='{lx + 660}' y='{ly + 4}'>shading: middle half of ten trials</text>")
    out.append("</svg>")
    path.write_text("\n".join(out) + "\n")


# ------------------------------------------------------------- high sigma
def highsigma_table(data: dict) -> tuple[str, list[dict]]:
    lines = [("| Case | Exact failure rate | Sigma | Interval covers the truth | "
              "Error, rms (worst) | Simulations, median (range) | Plain Monte Carlo for "
              "the same precision |"), "|---|---|---|---|---|---|---|"]
    rows = []
    for c in data["cases"]:
        lines.append(
            f"| {c['case']} | {c['truth']:.3g} | {c['truth_sigma']:.2f} | "
            f"{c['interval_covers_truth']} | {c['error_rms_pct']:.1f} % "
            f"({c['error_max_pct']:.1f} %) | {_fmt(c['simulations_median'])} "
            f"({c['simulations_min']:,} to {c['simulations_max']:,}) | "
            f"about {c['plain_monte_carlo_for_10pct']:.1e} (computed) |")
        rows.append({k: c[k] for k in ("case", "truth", "truth_sigma",
                                       "interval_covers_truth", "error_mean_pct",
                                       "error_rms_pct", "error_max_pct",
                                       "simulations_min", "simulations_median",
                                       "simulations_max", "exploring_runs_median",
                                       "plain_monte_carlo_for_10pct")})
    return "\n".join(lines), rows


def highsigma_figure(data: dict, path: Path) -> None:
    cases = [c for c in data["cases"] if c.get("runs")]
    W, H = 980, 360
    x0, y0, pw, ph = 80, 30, 860, 250
    lo, hi = 0.75, 1.3
    out = [(f"<svg xmlns='http://www.w3.org/2000/svg' width='{W}' height='{H}' "
            f"viewBox='0 0 {W} {H}' {FONT} font-size='13'>"),
           f"<rect width='{W}' height='{H}' fill='white'/>"]

    def sy(r):
        return y0 + ph * (1 - (min(max(r, lo), hi) - lo) / (hi - lo))

    for r in (0.8, 0.9, 1.0, 1.1, 1.2, 1.3):
        style = "stroke='#888' stroke-dasharray='5,4'" if r == 1.0 else "stroke='#e3e3e3'"
        out.append(f"<line x1='{x0}' x2='{x0 + pw}' y1='{sy(r):.1f}' y2='{sy(r):.1f}' "
                   f"{style}/>")
        out.append(f"<text x='{x0 - 8}' y='{sy(r) + 4:.1f}' text-anchor='end'>{r:.1f}</text>")
    block = pw / len(cases)
    for k, c in enumerate(cases):
        bx = x0 + k * block
        n = len(c["runs"])
        for i, run in enumerate(c["runs"]):
            x = bx + block * (i + 1) / (n + 1)
            est, (clo, chi) = run["estimate"] / c["truth"], run["ci95"]
            miss = not clo <= c["truth"] <= chi
            col = "#a65e1a" if miss else "#1f4e79"
            out.append(f"<line x1='{x:.1f}' x2='{x:.1f}' y1='{sy(clo / c['truth']):.1f}' "
                       f"y2='{sy(chi / c['truth']):.1f}' stroke='{col}' stroke-opacity='0.55'/>")
            out.append(f"<circle cx='{x:.1f}' cy='{sy(est):.1f}' r='2.6' fill='{col}'/>")
        if k:
            out.append(f"<line x1='{bx:.1f}' x2='{bx:.1f}' y1='{y0}' y2='{y0 + ph}' "
                       "stroke='#bbb'/>")
        out.append(f"<text x='{bx + block / 2:.1f}' y='{y0 + ph + 20}' "
                   f"text-anchor='middle'>{c['case']}</text>")
        out.append(f"<text x='{bx + block / 2:.1f}' y='{y0 + ph + 37}' "
                   f"text-anchor='middle' fill='#555'>covers {c['interval_covers_truth']}"
                   "</text>")
    out.append(f"<rect x='{x0}' y='{y0}' width='{pw}' height='{ph}' fill='none' "
               "stroke='black'/>")
    out.append(f"<text transform='translate({x0 - 48},{y0 + ph / 2}) rotate(-90)' "
               "text-anchor='middle'>estimate / exact rate</text>")
    ly = H - 14
    out.append(f"<circle cx='{x0 + 6}' cy='{ly - 4}' r='3' fill='#1f4e79'/>")
    out.append(f"<text x='{x0 + 16}' y='{ly}'>one seed: estimate and its 95 % interval</text>")
    out.append(f"<circle cx='{x0 + 340}' cy='{ly - 4}' r='3' fill='#a65e1a'/>")
    out.append(f"<text x='{x0 + 350}' y='{ly}'>interval misses the exact rate</text>")
    out.append("</svg>")
    path.write_text("\n".join(out) + "\n")


# ------------------------------------------------------------------ report
def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def report(opt: dict, hs: dict) -> str:
    opt_table, f = optimiser_table(opt)
    hs_table, _ = highsigma_table(hs)
    o5, b5 = f[("ota_5t", "pattern_search")], f[("ota_5t", "bayesian")]
    o2, b2 = f[("two_stage", "pattern_search")], f[("two_stage", "bayesian")]
    refs = {c["circuit"]: c["reference"] for c in opt["circuits"]}
    budgets = {c["circuit"]: c["budget"] for c in opt["circuits"]}
    cases = {c["case"]: c for c in hs["cases"]}
    p5 = cases["plane at 5 sigma"]
    covered = [int(c["interval_covers_truth"].split("/")[0]) for c in hs["cases"]]
    cover_lo, cover_hi = min(covered), max(covered)
    return f"""# Bifrost benchmark: what is measured so far

Generated by `benchmark/summarise.py` from `benchmark/results/*.json`; every
number below is read from those files. Nothing here was run against a
competitor yet, and nothing here was run on a circuit simulator yet: the
table says what each part is.

| Part | Status | What the numbers are |
|---|---|---|
| Sizing: pattern search against Bayesian optimisation | measured | evaluations of analytic circuit models (square-law OTAs), not simulations |
| High-sigma yield against exact failure rates | measured | full runs on formulas whose failure rate is known exactly |
| Channels: bytes/s, frames/s, error rate per channel and bit depth | not measured yet | needs the live Xvnc rig, and is to be re-run after the Channel v2 work lands |
| Design tasks with a simulator (5T OTA, two-stage OTA, LDO, comparator) | not measured yet | needs a simulator backend in this environment |
| Against virtuoso-bridge-lite and skillbridge | not measured | no number is quoted for either until it is measured or cited |

## 1. Sizing: how many simulations to reach the optimum

**Question.** Given the same bench, bounds, spec and objective, how many
simulations does each optimiser need, and how close to the true optimum does
it end?

**Setup.** Both optimisers are the server's own code (`optimiser.py` behind
`optimise_*`, `bayesopt.py` behind `bo_*`), driven round by round exactly as
the tools drive them; only the simulator is replaced by a formula, so the
true optimum is known. Objective: least power that meets every limit.

- **5T OTA**: width and length of the input pair and tail current (3
  variables, log scale); gain at least 40 dB, unity-gain bandwidth at least
  50 MHz, overdrive at least 0.1 V. The optimum is known analytically:
  {refs['ota_5t']['value'] * 1e6:.2f} uW.
- **Two-stage OTA**: 6 variables (first-stage size and current, second-stage
  size and current, compensation capacitor); gain at least 70 dB, bandwidth
  at least 20 MHz, phase margin at least 60 degrees, overdrive at least
  0.1 V. Reference: {refs['two_stage']['value'] * 1e6:.3f} uW, found by a
  {refs['two_stage']['grid']['grid_points']:,}-point grid refined by 20,000
  local evaluations; an estimate of the optimum, not a proof.
- Ten trials each: the designer's start point, then nine random starts
  in the box. Evaluation budget {budgets['ota_5t']} (5T) and
  {budgets['two_stage']} (two-stage); a round under way when the budget is
  reached is finished, so a trial can pass it by up to one round.

{opt_table}

![Gap to the optimum against evaluations](figures/optimisers.svg)

*Gap between the best point that meets the spec and the optimum, after each
evaluation: median of ten trials (line) and the middle half (shading).
Before a trial has found a point that meets the spec its gap is undefined;
the line starts once more than half of the trials have one.*

**Reading.** On the 5T OTA, Bayesian optimisation ended within
{b5['gap_max']:.2f} % of the optimum in every trial, using a median of
{_fmt(b5['ev_med'])} evaluations; the pattern search stopped after a median
of {_fmt(o5['ev_med'])}, a median {o5['gap_med']:.2f} % above it. On the
two-stage OTA, Bayesian optimisation ended within {b2['gap_max']:.2f} % in
every trial with a median of {_fmt(b2['ev_med'])} evaluations; the pattern
search reached within 2 % in {o2['w2']} of {o2['n']} trials and used its
whole budget in {o2['budget_stops']}. From the designer's start point it
ended {o2['designer_gap']:.0f} % above the optimum.

**What this does not show.** These are formulas, smooth by construction; a
real bench adds simulator noise and the occasional failed run, which the
Bayesian model treats as noise and the pattern search ignores. The pattern
search is a local method meant for fine-tuning from a working start, and
the random starts are harder for it than its intended use. Bayesian
optimisation costs its own computation, a median of {b5['ms']:.0f} ms (5T)
and {b2['ms']:.0f} ms (two-stage) per evaluation on this machine, small
against a simulation of seconds to minutes but not zero.

## 2. High-sigma yield: does the interval mean what it says?

**Question.** When `high_sigma_*` reports a failure rate with a 95 %
interval, does the interval contain the true rate about 95 % of the time,
and how many simulations does it take?

**Setup.** Three standard normal variation variables; the "simulator" is a
formula whose failure probability is exact: a plane at 5 and at 6 sigma
(probability Phi(-beta)), a slab failing on both sides (two separate
regions, 2 Phi(-5)), and a curved boundary whose nearest failure points lie
off the axis (exact value by numerical integration). Each case is run in
full (explore, find the failure points, sample) with {hs['seeds']}
different seeds.

{hs_table}

![High-sigma estimates against the exact rates](figures/highsigma.svg)

*Each point is one seed's estimate divided by the exact failure rate, with
its 95 % interval; the dashed line is the exact rate. Orange marks an
interval that misses it.*

**Reading.** At 5 sigma the estimate needs about
{_fmt(p5['simulations_median'])} simulations where plain Monte Carlo would
need about {p5['plain_monte_carlo_for_10pct']:.1e} for the same precision
(computed from the binomial variance, not run). The intervals cover the
exact rate in {cover_lo} to {cover_hi} of {hs['seeds']} seeds per case; a 95 %
interval should miss about one seed in twenty.

**What this does not show.** These formulas have a few smooth failure
regions that the search finds. A real circuit can fail in a region the
model never predicts; the estimate then misses it, which is why the result
lists the regions it sampled and states that assumption. The variation is
assumed Gaussian in the variables the designer exposes.

## Reproduce

```
PYTHONPATH=server/src:benchmark/design python3 benchmark/design/compare.py 10
PYTHONPATH=server/src python3 benchmark/yield/coverage.py 30
python3 benchmark/summarise.py
```
"""


def main() -> None:
    FIGURES.mkdir(exist_ok=True)
    opt = json.loads((RESULTS / "optimisers.json").read_text())
    hs = json.loads((RESULTS / "highsigma.json").read_text())
    write_csv(RESULTS / "optimisers.csv", optimiser_rows(opt))
    write_csv(RESULTS / "highsigma.csv", highsigma_table(hs)[1])
    optimiser_figure(opt, FIGURES / "optimisers.svg")
    highsigma_figure(hs, FIGURES / "highsigma.svg")
    (HERE / "REPORT.md").write_text(report(opt, hs))
    print("wrote REPORT.md, results/*.csv, figures/*.svg")


if __name__ == "__main__":
    main()
