"""Turn the benchmark's result files into CSV, charts and REPORT.md.

Every number in the report is read from benchmark/results/*.json here, so
the prose cannot drift from the data. Nothing is measured in this script.

    python3 benchmark/summarise.py
    python3 benchmark/summarise.py --web <portfolio>/src/pages/bifrost/benchmark.md
"""

from __future__ import annotations

import csv
import html
import json
import math
import re
import textwrap
import statistics as st
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
FIGURES = HERE / "figures"

NAMES = {"pattern_search": "Pattern search (optimise_*)",
         "bayesian": "Bayesian optimisation (bo_*)"}
CIRCUIT_NAMES = {"ota_5t": "5T OTA, 3 variables", "two_stage": "Two-stage OTA, 6 variables"}
#: Checked with a palette validator on a white surface: inside the lightness
#: band, above the chroma floor, apart under every colour-vision deficiency
#: (delta E 25 or more) and at least 3:1 against white.
COLOURS = {"pattern_search": "#c8641f", "bayesian": "#2370cd"}
GRID, MUTED = "#e3e3e3", "#555555"
FONT = ("font-family=\"system-ui, -apple-system, 'Segoe UI', 'Helvetica Neue', Arial, "
        "sans-serif\"")


def _svg_open(W: int, H: int, fid: str, title: str, desc: str) -> list[str]:
    """The opening of a figure: size, font, and a title and description for
    screen readers (the website shows the SVG inline)."""
    esc = {"&": "&amp;", "<": "&lt;", ">": "&gt;"}
    title, desc = ("".join(esc.get(ch, ch) for ch in t) for t in (title, desc))
    return [(f"<svg xmlns='http://www.w3.org/2000/svg' width='{W}' height='{H}' "
             f"viewBox='0 0 {W} {H}' {FONT} font-size='13' role='img' "
             f"aria-labelledby='{fid}-t {fid}-d'>"),
            f"<title id='{fid}-t'>{title}</title>", f"<desc id='{fid}-d'>{desc}</desc>",
            f"<rect width='{W}' height='{H}' fill='white'/>"]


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


def _span(circuit: dict) -> int:
    """Evaluations to plot: the budget, or more where a last round passed it."""
    return max([circuit["budget"]] + [len(t["curve"]) for trials in circuit["results"].values()
                                      for t in trials])


def _gap_curves(circuit: dict, method: str) -> list[list[float]]:
    """Gap to the optimum (%) after each evaluation, held after a trial stops."""
    ref, span = circuit["reference"]["value"], _span(circuit)
    out = []
    for t in circuit["results"][method]:
        gaps = [math.inf if v is None else 100 * (v / ref - 1) for v in t["curve"]]
        gaps += [gaps[-1]] * (span - len(gaps))
        out.append(gaps[:span])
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


def optimiser_figure(data: dict, path: Path,
                     xlabel: str = "evaluations (each one simulation in a real run)",
                     ylabel: str = "gap to the optimum (%)", fid: str = "fig-opt") -> None:
    W, H, pw, ph = 1000, 380, 400, 250
    lo_y, hi_y = math.log10(0.05), math.log10(2000)
    titles = " and ".join(c.get("title") or CIRCUIT_NAMES[c["circuit"]] for c in data["circuits"])
    out = _svg_open(W, H, fid, f"{ylabel.capitalize()} against {xlabel.split(' (')[0]}",
                    f"Two panels, {titles}. For each, the median over the trials of the gap "
                    "between the best design that meets the spec and the reference, after "
                    "each evaluation, on a log scale, for Bayesian optimisation and the "
                    "pattern search, with the middle half of the trials shaded.")
    for p, c in enumerate(data["circuits"]):
        x0, y0 = 80 + p * (pw + 90), 40
        budget = _span(c)

        def sx(e, x0=x0, budget=budget):
            return x0 + pw * e / budget

        def sy(g, y0=y0):
            g = min(max(g, 10 ** lo_y), 10 ** hi_y)
            return y0 + ph * (1 - (math.log10(g) - lo_y) / (hi_y - lo_y))

        title = c.get("title") or CIRCUIT_NAMES[c["circuit"]]
        out.append(f"<text x='{x0 + pw / 2}' y='{y0 - 14}' text-anchor='middle' "
                   f"font-weight='bold'>{title}</text>")
        for g in (0.1, 1, 10, 100, 1000):
            y = sy(g)
            out.append(f"<line x1='{x0}' x2='{x0 + pw}' y1='{y:.1f}' y2='{y:.1f}' "
                       f"stroke='{GRID}'/>")
            out.append(f"<text x='{x0 - 8}' y='{y + 4:.1f}' text-anchor='end'>{g:g}</text>")
        step = 10 if budget <= 40 else 20 if budget <= 120 else 40
        for e in range(0, budget + 1, step):
            out.append(f"<line x1='{sx(e):.1f}' x2='{sx(e):.1f}' y1='{y0 + ph}' "
                       f"y2='{y0 + ph + 5}' stroke='black'/>")
            out.append(f"<text x='{sx(e):.1f}' y='{y0 + ph + 20}' "
                       f"text-anchor='middle'>{e}</text>")
        out.append(f"<rect x='{x0}' y='{y0}' width='{pw}' height='{ph}' fill='none' "
                   "stroke='black'/>")
        out.append(f"<text x='{x0 + pw / 2}' y='{y0 + ph + 42}' text-anchor='middle'>"
                   f"{xlabel}</text>")
        out.append(f"<text transform='translate({x0 - 48},{y0 + ph / 2}) rotate(-90)' "
                   f"text-anchor='middle'>{ylabel}</text>")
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
                           "fill-opacity='0.12' stroke='none'/>")
            line = [f"{sx(e + 1):.1f},{sy(g):.1f}" for e, g in enumerate(med)
                    if math.isfinite(g)]
            if line:
                out.append(f"<polyline points='{' '.join(line)}' fill='none' "
                           f"stroke='{col}' stroke-width='2' stroke-linejoin='round' "
                           "stroke-linecap='round'/>")
    lx, ly = 80, H - 26
    trials = len(data["circuits"][0]["results"]["bayesian"])
    for k, method in enumerate(("bayesian", "pattern_search")):
        x = lx + k * 330
        out.append(f"<line x1='{x}' x2='{x + 28}' y1='{ly}' y2='{ly}' "
                   f"stroke='{COLOURS[method]}' stroke-width='2'/>")
        out.append(f"<text x='{x + 36}' y='{ly + 4}'>{NAMES[method]}: median</text>")
    out.append(f"<text x='{lx + 660}' y='{ly + 4}'>shading: middle half of {trials} trials"
               "</text>")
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
    out = _svg_open(W, H, "fig-hs", "High-sigma estimates against the exact failure rates",
                    "For each of four test cases, one point per seed: the estimated failure "
                    "rate divided by the exact rate, with its 95 % interval as a vertical "
                    "line. Points whose interval misses the exact rate are orange.")

    def sy(r):
        return y0 + ph * (1 - (min(max(r, lo), hi) - lo) / (hi - lo))

    for r in (0.8, 0.9, 1.0, 1.1, 1.2, 1.3):
        style = "stroke='#888'" if r == 1.0 else f"stroke='{GRID}'"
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
            col = COLOURS["pattern_search"] if miss else COLOURS["bayesian"]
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
    out.append(f"<circle cx='{x0 + 6}' cy='{ly - 4}' r='3' fill='{COLOURS['bayesian']}'/>")
    out.append(f"<text x='{x0 + 16}' y='{ly}'>one seed: estimate and its 95 % interval</text>")
    out.append(f"<circle cx='{x0 + 340}' cy='{ly - 4}' r='3' "
               f"fill='{COLOURS['pattern_search']}'/>")
    out.append(f"<text x='{x0 + 350}' y='{ly}'>interval misses the exact rate</text>")
    out.append("</svg>")
    path.write_text("\n".join(out) + "\n")


# ---------------------------------------------------- design tasks, SKY130
def _med(values):
    values = [v for v in values if v is not None]
    return st.median(values) if values else None


def sky130_rows(data: dict) -> list[dict]:
    rows = []
    for c in data["circuits"]:
        for method, trials in c["results"].items():
            for k, t in enumerate(trials):
                chk = t.get("check") or {}
                rows.append({"circuit": c["circuit"], "method": method, "trial": k,
                             "start": t["start"], "simulations": t["simulations"],
                             "rounds": t["rounds"],
                             "first_meets_spec_at": t["first_meets_spec_at"],
                             "first_meets_spec_round": t["first_meets_spec_round"],
                             "best_power_uw": None if t["best_power_w"] is None
                             else round(t["best_power_w"] * 1e6, 3),
                             "gap_pct": t["gap_pct"],
                             "within_5pct_at": t["within_5pct_at"],
                             "within_2pct_at": t["within_2pct_at"],
                             "stopped": t["stopped"], "seconds_wall": t["seconds_wall"],
                             "seconds_simulation": t["seconds_simulation"],
                             "seconds_optimiser": t["seconds_optimiser"],
                             "meets_spec_in_loop": chk.get("meets_in_loop"),
                             "meets_spec_on_resimulation": chk.get("meets_on_check")})
    return rows


def sky130_facts(data: dict) -> dict:
    facts = {}
    for c in data["circuits"]:
        for method, trials in c["results"].items():
            first = [t["first_meets_spec_at"] for t in trials
                     if t["first_meets_spec_at"] is not None]
            gaps = [t["gap_pct"] for t in trials if t["gap_pct"] is not None]
            # a trial that never met the spec counts as worse than any that did,
            # as it does in the figure's median curve
            ranked = [math.inf if t["gap_pct"] is None else t["gap_pct"] for t in trials]
            gap_med = st.median(ranked)
            w2 = [t["within_2pct_at"] for t in trials if t["within_2pct_at"] is not None]
            w5 = [t["within_5pct_at"] for t in trials if t["within_5pct_at"] is not None]
            wall = sum(t["seconds_wall"] for t in trials)
            facts[(c["circuit"], method)] = {
                "n": len(trials), "met": len(first),
                "first_med": _med(first), "first_min": min(first) if first else None,
                "first_max": max(first) if first else None,
                "first_round_med": _med([t["first_meets_spec_round"] for t in trials]),
                "gap_med": None if math.isinf(gap_med) else gap_med,
                "gap_max": max(gaps) if gaps else None, "gap_failed": len(trials) - len(gaps),
                "w2": len(w2), "w2_med": _med(w2), "w5": len(w5), "w5_med": _med(w5),
                "sims_med": _med([t["simulations"] for t in trials]),
                "sims_min": min(t["simulations"] for t in trials),
                "sims_max": max(t["simulations"] for t in trials),
                "rounds_med": _med([t["rounds"] for t in trials]),
                "wall_med": _med([t["seconds_wall"] for t in trials]),
                "sim_share": sum(t["seconds_simulation"] for t in trials) / wall if wall else None,
                "opt_ms_per_round": _med([1000 * t["seconds_optimiser"] / t["rounds"]
                                          for t in trials if t["rounds"]]),
                "budget_stops": sum("budget" in t["stopped"] or "used its" in t["stopped"]
                                    for t in trials),
                "designer_gap": trials[0]["gap_pct"],
                "designer_first": trials[0]["first_meets_spec_at"]}
    return facts


def sky130_table(data: dict) -> str:
    f = sky130_facts(data)
    lines = [("| Circuit | Method | First meets spec: simulations, median (range) | "
              "Rounds to that, median | Gap to the reference at the end, median (worst) | "
              "Trials within 2 % | Simulations to within 2 %, median |"),
             "|---|---|---|---|---|---|---|"]
    for c in data["circuits"]:
        for method in c["results"]:
            x = f[(c["circuit"], method)]
            first = ("never" if x["first_med"] is None else
                     f"{_fmt(x['first_med'])} ({x['first_min']} to {x['first_max']})")
            met = "" if x["met"] == x["n"] else f", {x['met']} of {x['n']} trials"
            gap = ("no design that meets the spec" if x["gap_med"] is None else
                   f"{x['gap_med']:.2f} % ({x['gap_max']:.2f} %" + (
                       f"; {_trials(x['gap_failed'])} never met the spec)" if x["gap_failed"]
                       else ")"))
            lines.append(f"| {c['title']} | {NAMES[method]} | {first}{met} | "
                         f"{_fmt(x['first_round_med'])} | {gap} | {x['w2']} of {x['n']} | "
                         f"{_fmt(x['w2_med'])} |")
    return "\n".join(lines)


def sky130_time_table(data: dict) -> str:
    f = sky130_facts(data)
    lines = [("| Circuit | Method | Simulations used, median (range) | Rounds, median | "
              "Stopped by the budget | Wall-clock per trial, median | Share spent simulating "
              "| Optimiser's own time per round, median |"),
             "|---|---|---|---|---|---|---|---|"]
    for c in data["circuits"]:
        for method in c["results"]:
            x = f[(c["circuit"], method)]
            lines.append(f"| {c['title']} | {NAMES[method]} | {_fmt(x['sims_med'])} "
                         f"({x['sims_min']} to {x['sims_max']}) | {_fmt(x['rounds_med'])} | "
                         f"{x['budget_stops']} of {x['n']} | {x['wall_med']:.1f} s | "
                         f"{100 * x['sim_share']:.0f} % | "
                         + ("under 1" if x["opt_ms_per_round"] < 1
                            else f"{x['opt_ms_per_round']:.0f}") + " ms |")
    return "\n".join(lines)


def sky130_checks(data: dict) -> dict:
    """Per circuit and method (and the reference): how the spec claims fared."""
    out = {}
    for c in data["circuits"]:
        groups = {m: [t["check"] for t in trials if t.get("check")]
                  for m, trials in c["results"].items()}
        groups["reference"] = [c["reference"]["check"]]
        metrics = [*c["spec"], c["objective"]["metric"]]
        for m, checks in groups.items():
            ran = [k for k in checks if k.get("ran")]
            claimed = [k for k in checks if k["meets_in_loop"]]
            largest = {}
            for metric in metrics:
                moved = [abs(k["change_pct"][metric]) for k in ran
                         if k["change_pct"].get(metric) is not None]
                largest[metric] = max(moved) if moved else None
            flips = []
            for k in claimed:
                if k["meets_on_check"]:
                    continue
                worst = min(((v, name) for name, v in k["margins_on_check"].items()
                             if v is not None), default=(None, None))
                flips.append({"metric": worst[1],
                              "missed_by_pct": None if worst[0] is None else -100 * worst[0],
                              "loop": k["margins_in_loop"].get(worst[1])})
            out[(c["circuit"], m)] = {"title": c["title"], "designs": len(checks),
                                      "ran": len(ran), "claimed": len(claimed),
                                      "held": sum(k["meets_on_check"] for k in claimed),
                                      "largest_change_pct": largest, "flips": flips}
    return out


def _small(x: float | None) -> str:
    """A small percentage, readable: no exponent."""
    if x is None:
        return "-"
    if x == 0:
        return "0 %"
    return "under 0.001 %" if x < 0.001 else f"{x:.2g} %"


def sky130_check_table(data: dict) -> str:
    lines = [("| Circuit | Designs | Met the spec in the loop | Still meet it on "
              "re-simulation | Largest change: gain, bandwidth, phase margin, power |"),
             "|---|---|---|---|---|"]
    names = {**NAMES, "reference": "The reference design"}
    for (circuit, m), x in sky130_checks(data).items():
        ch = x["largest_change_pct"]
        moved = ", ".join(_small(ch[k])
                          for k in ("dc_gain_db", "ugbw_hz", "phase_margin_deg", "power_w"))
        lines.append(f"| {x['title']} | {names[m]}, {x['ran']} of {x['designs']} re-simulated | "
                     f"{x['claimed']} | {x['held']} of {x['claimed']} | {moved} |")
    return "\n".join(lines)


def sky130_flip_text(data: dict) -> str:
    """Say exactly which spec claims did not survive, and by how much."""
    words = {"dc_gain_db": "gain", "ugbw_hz": "unity-gain bandwidth",
             "phase_margin_deg": "phase margin"}
    flips = [(k, f) for k, x in sky130_checks(data).items() for f in x["flips"]]
    if not flips:
        return ("Every design that met the spec in the loop still meets it on "
                "re-simulation.")
    parts = []
    for (circuit, m), f in flips:
        title = next(c["title"] for c in data["circuits"] if c["circuit"] == circuit)
        parts.append(f"{title.split(',')[0]}, {NAMES.get(m, m).split(' (')[0]}: "
                     f"{words.get(f['metric'], f['metric'])} missed by "
                     f"{f['missed_by_pct']:.2g} % (its margin in the loop was "
                     f"{100 * f['loop']:.2g} %)")
    n = len(flips)
    return (f"{n} design{'s' if n != 1 else ''} that met the spec in the loop "
            f"{'do' if n != 1 else 'does'} not on re-simulation: " + "; ".join(parts) + ". "
            "Each sat on the limit that binds, as an optimiser that minimises power leaves "
            "it, and the finer frequency grid of the re-simulation moved it across. A claim "
            "that a design meets its spec is only as fine as the measurement behind it: "
            "sign off with margin, or put the margin into the spec the optimiser is given.")


def sky130_reference_table(data: dict) -> str:
    units = {"w": ("µm", 1e6), "l": ("µm", 1e6), "i": ("µA", 1e6), "c": ("pF", 1e12)}
    lines = ["| Circuit | Lowest power found | Design | Gain | Bandwidth | Phase margin |",
             "|---|---|---|---|---|---|"]
    for c in data["circuits"]:
        r = c["reference"]
        vals = []
        for k, v in r["design"]["values"].items():
            unit, scale = units.get(k[0], ("", 1.0))
            vals.append(f"{k} {v * scale:.3g} {unit}")
        m = r["design"]["metrics"]
        lines.append(f"| {c['title']} | {r['value'] * 1e6:.2f} µW | {', '.join(vals)} | "
                     f"{m['dc_gain_db']:.1f} dB | {m['ugbw_hz'] / 1e6:.1f} MHz | "
                     f"{m['phase_margin_deg']:.1f}° |")
    return "\n".join(lines)


# ---------------------------------------------------------------- channels
def _default(e: dict) -> bool:
    """A read with the channel's defaults (an old checkout has no options)."""
    return e.get("compress") in (None, True) and e.get("stream") in (None, True)


def _px_label(e: dict) -> str:
    label = f"{e['bits']} bit, {e['payload']}"
    if not _default(e):
        label += ", no gzip" + ("" if e.get("stream") else ", no streaming")
    return label


def _px_order(e: dict) -> tuple:
    payloads = ["netlist text, 2 kB", "netlist text, 20 kB", "random bytes, 20 kB",
                "PSF-style text, 300 kB"]
    big = e["payload"].startswith("PSF")
    return (not _default(e), big, -e["bits"], payloads.index(e["payload"]))


def channel_pairs(before: dict | None, after: dict) -> tuple[list, list]:
    """(label, before entry, after entry) rows for pixel reads and uploads."""
    b_px = {(e["bits"], e["payload"]): e for e in (before or {}).get("pixel", [])}
    px = []
    for e in sorted(after.get("pixel", []), key=_px_order):
        px.append((_px_label(e), b_px.get((e["bits"], e["payload"])) if _default(e) else None, e))
    seen = {(e["bits"], e["payload"]) for _, _, e in px if _default(e)}
    px += [(_px_label(e), e, None) for k, e in b_px.items() if k not in seen]
    b_up = {(e["payload"], e["compression"]): e for e in (before or {}).get("upload", [])}
    a_up = {(e["payload"], e["compression"]): e for e in after.get("upload", [])}
    keys = list(b_up) + [k for k in a_up if k not in b_up]
    up = [(k[0] + (", gzip if it helps" if k[1] != "none" else ""), b_up.get(k), a_up.get(k))
          for k in keys]
    return px, up


def channel_rows(before: dict | None, after: dict) -> list[dict]:
    rows = []
    for version, ch in (("before", before), ("after", after)):
        if not ch:
            continue
        commit = ch["environment"]["commit"]
        for e in ch.get("pixel", []):
            rows.append({"version": version, "commit": commit, "channel": "pixel read",
                         "bits": e["bits"], "payload": e["payload"],
                         "compress": e.get("compress"), "stream": e.get("stream"),
                         "bytes": e["bytes"], "attempts": e["attempts"], "errors": e["errors"],
                         "seconds_median": round(e.get("seconds_median", 0), 3),
                         "bytes_per_s_median": round(e.get("bytes_per_s_median", 0), 1),
                         "frames": e.get("frames"),
                         "frames_per_s_median": round(e.get("frames_per_s_median", 0), 3),
                         "crc_retries": e.get("retries_total")})
        for e in ch.get("upload", []):
            rows.append({"version": version, "commit": commit, "channel": "terminal upload",
                         "bits": "", "payload": e["payload"], "compress": e["compression"],
                         "stream": "", "bytes": e["bytes"], "attempts": e["attempts"],
                         "errors": e["errors"],
                         "seconds_median": round(e.get("seconds_median", 0), 3),
                         "bytes_per_s_median": round(e.get("bytes_per_s_median", 0), 1),
                         "frames": "", "frames_per_s_median": "", "crc_retries": ""})
        sh = ch.get("shell")
        if sh:
            rows.append({"version": version, "commit": commit,
                         "channel": "remote shell round trip", "bits": "",
                         "payload": sh["payload"], "compress": "", "stream": "", "bytes": "",
                         "attempts": sh["attempts"], "errors": sh["errors"],
                         "seconds_median": round(sh["seconds_median"], 3),
                         "bytes_per_s_median": "", "frames": "", "frames_per_s_median": "",
                         "crc_retries": ""})
    return rows


def _cell(e: dict | None, digits: int = 2) -> str:
    if e is None:
        return "-"
    if "seconds_median" not in e:
        return "failed"
    return f"{e['seconds_median']:.{digits}f} s ({e['bytes_per_s_median']:,.0f} B/s)"


def _speedup(b: dict | None, a: dict | None) -> str:
    if not b or not a or "seconds_median" not in b or "seconds_median" not in a:
        return "-"
    return f"{b['seconds_median'] / a['seconds_median']:.1f}x"


def _errors(b: dict | None, a: dict | None) -> str:
    return " / ".join("-" if e is None else f"{e['errors']} of {e['attempts']}" for e in (b, a))


def channel_tables(before: dict | None, after: dict) -> tuple[str, str, str]:
    px, up = channel_pairs(before, after)
    t1 = ["| Bits per cell, payload | Before: time (bytes/s) | Channel v2: time (bytes/s) | "
          "Faster by | Frames, before / v2 | Errors, before / v2 |",
          "|---|---|---|---|---|---|"]
    for label, b, a in px:
        frames = " / ".join("-" if e is None else _fmt(e.get("frames")) for e in (b, a))
        t1.append(f"| {label} | {_cell(b)} | {_cell(a)} | {_speedup(b, a)} | {frames} | "
                  f"{_errors(b, a)} |")
    t2 = ["| Payload | Before: time (bytes/s) | Channel v2: time (bytes/s) | Errors, before / v2 |",
          "|---|---|---|---|"]
    for label, b, a in up:
        after_cell = "not re-run" if a is None and b is not None else _cell(a, 1)
        t2.append(f"| {label} | {_cell(b, 1)} | {after_cell} | {_errors(b, a)} |")

    def sh(ch):
        x = (ch or {}).get("shell")
        return "-" if not x else (f"{x['seconds_median']:.2f} s median ({x['seconds_min']:.2f} "
                                  f"to {x['seconds_max']:.2f} s, {x['errors']} errors in "
                                  f"{x['attempts']})")
    shell = f"before {sh(before)}; Channel v2 {sh(after)}"
    return "\n".join(t1), "\n".join(t2), shell


def channel_figure(before: dict | None, after: dict, path: Path) -> None:
    """Before and after on one log axis: a dot per version, joined per row."""
    px, up = channel_pairs(before, after)
    groups = [("Pixel channel: reading a file from the screen", px),
              ("Terminal: uploading a file as typed keystrokes", up)]
    values = [e["bytes_per_s_median"] for _, rows in groups for row in rows for e in row[1:]
              if e and "bytes_per_s_median" in e]
    lo, hi = math.floor(math.log10(min(values))), math.ceil(math.log10(max(values)))
    rows = sum(len(g[1]) for g in groups)
    W, x0, pw, row = 1000, 330, 560, 24
    H = 30 + rows * row + len(groups) * 34 + 86

    def sx(v):
        return x0 + pw * (math.log10(v) - lo) / (hi - lo)

    out = _svg_open(W, H, "fig-chan", "Channel throughput before and after Channel v2",
                    "One row per configuration, bytes per second on a log scale: an orange "
                    "dot for the channel before Channel v2 and a blue dot after it, joined by "
                    "a grey line. Pixel-channel reads above, terminal uploads below.")
    plot_top, y = 30, 30
    marks = []
    for title, items in groups:
        y += 22
        marks.append(f"<text x='{x0 - 320}' y='{y}' font-weight='bold'>{title}</text>")
        y += 12
        for label, b, a in items:
            if b and not a:
                label += " (before only)"
            cy = y + row / 2 - 2
            marks.append(f"<text x='{x0 - 12}' y='{cy + 4:.1f}' text-anchor='end'>{label}</text>")
            pts = [(e["bytes_per_s_median"], COLOURS[k]) for e, k in
                   ((b, "pattern_search"), (a, "bayesian")) if e and "bytes_per_s_median" in e]
            if len(pts) == 2:
                marks.append(f"<line x1='{sx(pts[0][0]):.1f}' x2='{sx(pts[1][0]):.1f}' "
                             f"y1='{cy:.1f}' y2='{cy:.1f}' stroke='#9a9a9a' stroke-width='2'/>")
            for v, col in pts:
                marks.append(f"<circle cx='{sx(v):.1f}' cy='{cy:.1f}' r='5' fill='{col}' "
                             "stroke='white' stroke-width='2'/>")
            if pts:
                v = max(p[0] for p in pts)
                shown = a["bytes_per_s_median"] if a and "bytes_per_s_median" in a else v
                marks.append(f"<text x='{sx(v) + 10:.1f}' y='{cy + 4:.1f}' fill='{MUTED}'>"
                             f"{shown:,.0f}</text>")
            y += row
    bottom = y + 2
    out += [f"<line x1='{sx(10 ** k):.1f}' x2='{sx(10 ** k):.1f}' y1='{plot_top}' "
            f"y2='{bottom}' stroke='{GRID}'/>" for k in range(lo, hi + 1)]
    out += marks
    for k in range(lo, hi + 1):
        out.append(f"<text x='{sx(10 ** k):.1f}' y='{bottom + 18}' text-anchor='middle'>"
                   f"{10 ** k:,}</text>")
    out.append(f"<text x='{x0 + pw / 2}' y='{bottom + 40}' text-anchor='middle'>"
               "bytes per second, median of the attempts (log scale; loopback rig, no network)"
               "</text>")
    ly = bottom + 66
    tags = [("pattern_search", f"before Channel v2 (commit {before['environment']['commit']})"
             if before else "before Channel v2"),
            ("bayesian", f"Channel v2 (commit {after['environment']['commit']})")]
    for k, (col, text) in enumerate(tags):
        x = x0 + k * 300
        out.append(f"<circle cx='{x}' cy='{ly - 4}' r='5' fill='{COLOURS[col]}'/>")
        out.append(f"<text x='{x + 12}' y='{ly}'>{text}</text>")
    out.append("</svg>")
    path.write_text("\n".join(out) + "\n")


# ------------------------------------------------------------- competitors
#: What each tool says about itself, from its own pages (read 2026-12-05;
#: virtuoso-bridge-lite's network mode, VB_DAEMON_LISTEN_ALL, 2026-12-06 from
#: its .env template and ramic_bridge.il).
#: No number appears here unless it was measured in this benchmark.
SOURCES = {
    1: "https://github.com/Arcadia-1/virtuoso-bridge-lite",
    2: "https://virtuoso-bridge.tokenzhang.com/guide/",
    3: "https://github.com/unihd-cag/skillbridge",
    4: "https://unihd-cag.github.io/skillbridge/",
}
COMPETITORS = [
    ("Licence", "Apache-2.0", "MIT [1]", "LGPL-3.0 [3]"),
    ("How it reaches Virtuoso",
     "a VNC session: keystrokes in, pixels out; SSH, a shared filesystem or the "
     "clipboard when they are open",
     "an SSH tunnel to a daemon that Virtuoso loads from the CIW; the daemon listens "
     "on 127.0.0.1, or on the network where set to [1, 2]",
     "an IPC server loaded into Virtuoso; the Python client talks to it over a "
     "socket [3, 4]"),
    ("Needs software run on the Virtuoso host beyond the desktop",
     "no: its helpers are typed in through the keyboard",
     "yes: a daemon loaded from the CIW, reached over SSH or the network [1, 2]",
     "yes: an IPC server loaded into Virtuoso and a Python client that can reach "
     "its socket [3, 4]"),
    ("Simulation and sizing it ships",
     "OCEAN runs, Maestro read and run, corners, Monte Carlo, pattern-search "
     "optimiser, Bayesian sizing, high-sigma yield",
     "Maestro, standalone Spectre with PSF parsing, an optimizer workflow [1, 2]",
     "none stated; it runs SKILL functions from Python [3, 4]"),
    ("Speed where SSH is open", "measured in this section: commands, files, SKILL calls",
     "measured in this section: commands, files, SKILL calls; no published numbers "
     "found [1, 2]",
     "measured in this section: SKILL calls; no published numbers found [3, 4]"),
    ("Design tasks, spec to verified design",
     "measured with ngspice on SKY130 (section 1); not on Virtuoso",
     "not measured here", "not measured here"),
]


def competitor_table() -> str:
    lines = ["| | Bifrost | virtuoso-bridge-lite | skillbridge |", "|---|---|---|---|"]
    for row in COMPETITORS:
        lines.append("| " + " | ".join(row) + " |")
    refs = "\n".join(f"[{k}] {u}" for k, u in SOURCES.items())
    return "\n".join(lines) + "\n\n" + refs.replace("\n", "  \n")


# ----------------------------------------------- competitors: the measured run
#: Each tool's default path, the one the pictures compare; the full table at
#: the end has every path. Bifrost's SKILL relay rides its SSH connection, so
#: its default for SKILL is that relay over paramiko.
DEFAULT_PATHS = {("Bifrost", "paramiko"), ("Bifrost", "SKILL relay over SSH (paramiko)"),
                 ("virtuoso-bridge-lite", "OpenSSH, ControlMaster"),
                 ("virtuoso-bridge-lite", "its tunnel and daemon"),
                 ("skillbridge", "Unix socket (its default), through ssh -N -L")}
SHORT_PATHS = {"OpenSSH, ControlMaster": "OpenSSH, ControlMaster",
               "its tunnel and daemon": "its tunnel and daemon",
               "Unix socket (its default), through ssh -N -L": "Unix socket, its default",
               "TCP, through ssh -N -L": "TCP",
               "SKILL relay over SSH (paramiko)": "SKILL relay over SSH, paramiko",
               "SKILL relay over SSH (ssh binary)": "SKILL relay over SSH, ssh binary",
               "SKILL relay over the TCP relay (TLS)": "SKILL relay over the TCP relay"}
TOOLS = ("Bifrost", "virtuoso-bridge-lite", "skillbridge")
#: Categorical slots 1 to 3 of the reference palette, validated all-pairs on
#: white (CVD delta E 12.6, normal-vision 23.0). Orange and aqua sit under 3:1
#: against white, so every mark carries a visible label.
TOOL_COLOURS = {"Bifrost": "#257de0", "virtuoso-bridge-lite": "#f47230",
                "skillbridge": "#00b894"}
INK, INK_2, HAIR = "#191919", "#666666", "#d9d9d9"
FILE_OPS = ("connect_shell", "shell", "download_1MB", "upload_100kB")
SKILL_OPS = ("connect_skill", "skill_small", "skill_100kB", "skill_1MB")
#: Shorter task names for the pictures.
TASKS = {"connect_shell": "Connect, then run a first command",
         "shell": "Run a short command",
         "download_1MB": "Download a 1 MB file",
         "upload_100kB": "Upload a 100 kB file",
         "connect_skill": "Open SKILL connection, first call",
         "skill_small": "SKILL call, short reply",
         "skill_100kB": "SKILL call, 100 kB reply",
         "skill_1MB": "SKILL call, 1 MB reply"}
#: The same tasks as they read in a sentence.
PHRASES = {"connect_shell": "connecting and running a first command",
           "shell": "running a command",
           "download_1MB": "downloading a 1 MB file",
           "upload_100kB": "uploading a 100 kB file",
           "connect_skill": "opening a SKILL connection and making a first call",
           "skill_small": "short SKILL calls",
           "skill_100kB": "calls with a 100 kB answer",
           "skill_1MB": "calls with a 1 MB answer"}
#: The two kinds of task, as the pictures group them.
GROUPS = (("Commands and files, over SSH", FILE_OPS),
          ("SKILL calls, answered by a stand-in Virtuoso", SKILL_OPS))
#: Who races at commands and files: skillbridge carries SKILL only.
RACERS = ("Bifrost", "virtuoso-bridge-lite")


def _ms(x: float) -> str:
    return f"{x:.2f}" if x < 10 else f"{x:.1f}" if x < 100 else f"{x:,.0f}"


def _comp_row(comp: dict, rtt: int, op: str, tool: str, how: str) -> dict | None:
    return next((r for r in comp["rows"] if r["rtt_ms"] == rtt and r["op"] == op
                 and r["tool"] == tool and r["how"] == how), None)


def _variants(comp: dict) -> list[tuple[str, str, str]]:
    """(op, tool, path) in the harness's order, each once."""
    seen, out = set(), []
    for r in comp["rows"]:
        key = (r["op"], r["tool"], r["how"])
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def competitor_rows(comp: dict) -> list[dict]:
    rows = []
    for r in comp["rows"]:
        parts = r.get("parts") or {}
        opened = parts.get("open_ms")
        rows.append({"rtt_ms": r["rtt_ms"], "op": r["op"], "operation": comp["ops"][r["op"]],
                     "tool": r["tool"], "path": r["how"], "n": r["n"],
                     "median_ms": r["median_ms"], "min_ms": r["min_ms"], "max_ms": r["max_ms"],
                     "errors": r["errors"], "verify_ms": parts.get("verify_ms", ""),
                     "transfer_ms": parts.get("transfer_ms", ""),
                     "hash_in_reply": "yes" if parts.get("check_in_reply") else "",
                     "client_sha256_ms": parts.get("client_sha256_ms", ""),
                     "checksum_ms": parts.get("checksum_ms", ""),
                     "open_ms_median": round(st.median(opened), 2) if opened else ""})
    return rows


def competitor_measured_table(comp: dict, ops=None, tools=None) -> str:
    rtts = [c["rtt_ms"] for c in comp["conditions"]]
    best = {}
    for op in comp["ops"]:
        for rtt in rtts:
            cands = [r for r in comp["rows"] if r["op"] == op and r["rtt_ms"] == rtt
                     and (not tools or r["tool"] in tools)]
            if cands:
                best[(op, rtt)] = min(r["median_ms"] for r in cands)
    split = {(sp["op"], sp["tool"], rtt) for rtt in rtts for sp in splits(comp, rtt)}
    head = ["Operation", "Tool", "Path"] + [
        "Loopback, ms" if rtt == 0 else f"{rtt} ms round trip, ms" for rtt in rtts] + ["n", "Errors"]
    lines = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    last_op = None
    for op, tool, how in _variants(comp):
        if (ops and op not in ops) or (tools and tool not in tools):
            continue
        cells = []
        n, errors = None, 0
        for rtt in rtts:
            r = _comp_row(comp, rtt, op, tool, how)
            if r is None:
                cells.append("-")
                continue
            n, errors = r["n"], errors + r["errors"]
            med = _ms(r["median_ms"])
            if best.get((op, rtt)) == r["median_ms"]:
                med = f"**{med}**"
            if (op, tool, rtt) in split and (tool, how) in DEFAULT_PATHS:
                med += " §"
            cells.append(f"{med} ({_ms(r['min_ms'])} to {_ms(r['max_ms'])})")
        parts = [(_comp_row(comp, rtt, op, tool, how) or {}).get("parts") or {} for rtt in rtts]
        mark = (" †" if any(p.get("verify_ms") or p.get("check_in_reply") for p in parts)
                else " ‡" if any("checksum_ms" in p for p in parts) else "")
        path = SHORT_PATHS.get(how, how) + mark
        name = comp["ops"][op] if op != last_op else ""
        last_op = op
        lines.append("| " + " | ".join([name, tool, path] + cells + [str(n), str(errors)]) + " |")
    return "\n".join(lines)


def _default_row(comp: dict, rtt: int, op: str, tool: str) -> dict | None:
    return next((r for r in comp["rows"] if r["rtt_ms"] == rtt and r["op"] == op
                 and r["tool"] == tool and (tool, r["how"]) in DEFAULT_PATHS), None)


def racers(op: str) -> tuple[str, ...]:
    """The tools that race at a task: all three at SKILL, two at commands and files."""
    return TOOLS if op in SKILL_OPS else RACERS


def race(comp: dict, rtt: int, op: str) -> dict:
    """One task under one condition: each tool's default time, the winner, its margin."""
    rows = {t: _default_row(comp, rtt, op, t) or {} for t in racers(op)}
    times = {t: r.get("median_ms") for t, r in rows.items()}
    ran = sorted((v, t) for t, v in times.items() if v is not None)
    winner = ran[0][1]
    margin = ran[1][0] / ran[0][0] if len(ran) > 1 else None
    parts = {t: r.get("parts") or {} for t, r in rows.items()}
    return {"times": times, "winner": winner, "margin": margin, "parts": parts,
            "checked": {t for t, p in parts.items() if p.get("verify_ms")},
            "summed": {t for t, p in parts.items() if "checksum_ms" in p},
            "unclear": _unclear(comp, rtt, op, ran)}


def _mark(r: dict, tool: str) -> str:
    """† an upload read back and hash-checked; ‡ a SKILL call carrying a checksum."""
    return " †" if tool in r["checked"] else " ‡" if tool in r["summed"] else ""


def _x(r: float) -> str:
    return f"{r:.1f}×" if r < 10 else f"{r:.0f}×"


def _esc(t: str) -> str:
    return html.escape(t, quote=False)


def _svg(W: int, H: int, fid: str, title: str, desc: str) -> list[str]:
    return [(f"<svg xmlns='http://www.w3.org/2000/svg' width='{W}' height='{H}' "
             f"viewBox='0 0 {W} {H}' {FONT} font-size='13' role='img' "
             f"aria-labelledby='{fid}-t {fid}-d'>"),
            f"<title id='{fid}-t'>{_esc(title)}</title>", f"<desc id='{fid}-d'>{_esc(desc)}</desc>",
            f"<rect width='{W}' height='{H}' fill='white'/>"]


def _legend(out: list[str], x: float, y: float, tools=TOOLS) -> None:
    for tool in tools:
        out.append(f"<rect x='{x}' y='{y - 10}' width='12' height='12' rx='3' "
                   f"fill='{TOOL_COLOURS[tool]}'/>")
        out.append(f"<text x='{x + 18}' y='{y}' fill='{INK}'>{tool}</text>")
        x += 18 + 7.2 * len(tool) + 26


def _notes(out: list[str], x: float, y: float, notes: list[tuple[str, str]]) -> float:
    """Footnotes: each a list of lines, the first marked, the rest indented."""
    for colour, text in notes:
        for k, line in enumerate(text.split("\n")):
            out.append(f"<text x='{x + (9 if k else 0)}' y='{y}' fill='{colour}'>"
                       f"{_esc(line)}</text>")
            y += 18
        y += 6
    return y


def _rounded_bar(x1: float, y0: float, length: float, h: float = 14, rr: float = 4) -> str:
    """A bar square at the baseline with a 4 px rounded data end."""
    x2 = x1 + length
    rr = min(rr, length / 2)
    return (f"M{x1:.1f},{y0:.1f} H{x2 - rr:.1f} Q{x2:.1f},{y0:.1f} {x2:.1f},{y0 + rr:.1f} "
            f"V{y0 + h - rr:.1f} Q{x2:.1f},{y0 + h:.1f} {x2 - rr:.1f},{y0 + h:.1f} H{x1:.1f} Z")


#: The pictures are drawn at the width of the website's text column, so
#: they show at full size there and their 13 px text stays 13 px.
FIG_W = 700
#: Said under every picture with SKILL in it (owner, 2026-12-06: say plainly).
STAND_IN = ("The SKILL rows are against a stand-in Virtuoso, not a real one: it answers\n"
            "each call at once, so they time each tool's own path to Virtuoso and back.")


def splits(comp: dict, rtt: int) -> list[dict]:
    """Default paths whose SKILL times fell into two groups, which makes a median
    say less than usual: a wide gap, and at least three in ten on each side."""
    found = []
    for op in SKILL_OPS[1:]:
        for tool in TOOLS:
            r = _default_row(comp, rtt, op, tool) or {}
            s = sorted(r.get("samples_ms") or [])
            if len(s) < 4:
                continue
            gap, i = max((s[k + 1] - s[k], k) for k in range(len(s) - 1))
            lo, hi = s[:i + 1], s[i + 1:]
            if gap < 15 or gap < 0.25 * s[i] or min(len(lo), len(hi)) < max(2, round(0.3 * len(s))):
                continue
            found.append({"op": op, "tool": tool, "lo": lo, "hi": hi, "n": len(s),
                          "median": r["median_ms"]})
    return found


#: Under the table of every measurement, when a median sits between two groups.
SPLIT_KEY = ("\n§ Two groups: this tool's calls fell into a quick and a slow group, so its\n"
             "median depends on how many landed in each.")


def _split_note(sp: dict, rtt: int) -> str:
    where = "Over the network" if rtt else "On one machine"
    return (f"§ {where}, {sp['tool']}'s {PHRASES[sp['op']]} fell into two groups,\n"
            f"{len(sp['lo'])} of {sp['n']} near {st.median(sp['lo']):.0f} ms and {len(sp['hi'])} near "
            f"{st.median(sp['hi']):.0f} ms; its median sits between the two.")


def _unclear(comp: dict, rtt: int, op: str, ran: list) -> dict | None:
    """The split (see splits) that leaves a task with no clear winner: a tool
    whose quick calls all beat the winner's median, or a winner whose slow calls
    all lost to the next tool's median. Its median alone would then pick the
    winner by how many calls happened to land in each group."""
    if len(ran) < 2:
        return None
    (win_v, win_t), (next_v, _) = ran[0], ran[1]
    for sp in splits(comp, rtt):
        if sp["op"] == op and ((sp["tool"] != win_t and sp["lo"][-1] < win_v) or
                               (sp["tool"] == win_t and sp["hi"][0] > next_v)):
            return sp
    return None


def winners_figure(comp: dict, path: Path) -> None:
    """The verdict in one picture: the fastest tool at each task, both conditions."""
    rtts = [c["rtt_ms"] for c in comp["conditions"]]
    left, colw, rowh = 16, 206, 38
    cx = [272, 486]
    title = "Bifrost, virtuoso-bridge-lite and skillbridge: who is faster"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>Each tool on its default path, by median "
            "time. The number: how many times</text>",
            f"<text x='{left}' y='70' fill='{INK_2}'>faster the winner was than the next "
            "tool.</text>"]
    y = 104
    heads = [("On one machine", "loopback") if r == 0 else ("Over a network", f"{r} ms round trip")
             for r in rtts]
    for k, (h1, h2) in enumerate(heads):
        body.append(f"<text x='{cx[k]}' y='{y}' font-weight='bold' fill='{INK}'>{h1}</text>")
        body.append(f"<text x='{cx[k]}' y='{y + 17}' fill='{INK_2}'>{h2}</text>")
    y += 17
    desc = []
    for group, ops in GROUPS:
        y += 40
        body.append(f"<text x='{left}' y='{y - 10}' font-size='12' font-weight='bold' "
                    f"letter-spacing='0.6' fill='{INK_2}'>{_esc(group.upper())}</text>")
        for op in ops:
            body.append(f"<line x1='{left}' x2='{FIG_W - 14}' y1='{y}' y2='{y}' stroke='{HAIR}'/>")
            cy = y + rowh / 2
            races = [race(comp, rtt, op) for rtt in rtts]
            mark = (" †" if any(r["checked"] for r in races) else
                    " ‡" if any(r["summed"] for r in races) else "")
            if any(sp["op"] == op for rtt in rtts for sp in splits(comp, rtt)):
                mark += " §"
            body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{_esc(TASKS[op])}"
                        f"{mark}</text>")
            for k, r in enumerate(races):
                tip = "; ".join(f"{name}: {_ms(v)} ms" for name, v in r["times"].items()
                                if v is not None)
                if r["unclear"]:
                    body.append(f"<g><title>{_esc(TASKS[op])}, {heads[k][0].lower()} "
                                f"({heads[k][1]}): no clear winner, as {r['unclear']['tool']}'s "
                                f"calls fell into two groups. {_esc(tip)}</title>")
                    body.append(f"<rect x='{cx[k]}' y='{cy - 14}' width='{colw}' height='28' "
                                f"rx='6' fill='{INK_2}' fill-opacity='0.08'/>")
                    body.append(f"<rect x='{cx[k]}' y='{cy - 14}' width='6' height='28' rx='2' "
                                f"fill='{INK_2}'/>")
                    body.append(f"<text x='{cx[k] + 15}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                                "No clear winner</text>")
                    body.append(f"<text x='{cx[k] + colw - 10}' y='{cy + 4.5:.1f}' "
                                f"text-anchor='end' fill='{INK_2}'>§</text></g>")
                    desc.append(f"{TASKS[op]}, {heads[k][0]}: no clear winner")
                    continue
                t = r["winner"]
                col = TOOL_COLOURS[t]
                margin = _x(r["margin"]) if r["margin"] else "only one"
                body.append(f"<g><title>{_esc(TASKS[op])}, {heads[k][0].lower()} "
                            f"({heads[k][1]}): {t} fastest, by {margin}. {_esc(tip)}</title>")
                body.append(f"<rect x='{cx[k]}' y='{cy - 14}' width='{colw}' height='28' rx='6' "
                            f"fill='{col}' fill-opacity='0.13'/>")
                body.append(f"<rect x='{cx[k]}' y='{cy - 14}' width='6' height='28' rx='2' "
                            f"fill='{col}'/>")
                body.append(f"<text x='{cx[k] + 15}' y='{cy + 4.5:.1f}' font-weight='bold' "
                            f"fill='{INK}'>{t}</text>")
                body.append(f"<text x='{cx[k] + colw - 10}' y='{cy + 4.5:.1f}' text-anchor='end' "
                            f"fill='{INK}'>{margin}</text></g>")
                desc.append(f"{TASKS[op]}, {heads[k][0]}: {t}, {margin} faster")
            y += rowh
        body.append(f"<line x1='{left}' x2='{FIG_W - 14}' y1='{y}' y2='{y}' stroke='{HAIR}'/>")
    y += 34
    _legend(body, left, y, TOOLS)
    y = _notes(body, left, y + 26, [
        (INK, STAND_IN),
        (INK_2, "skillbridge carries SKILL only, so it races in the SKILL rows alone."),
        (INK_2, "† Bifrost reads every upload back and checks its hash, which takes time;\n"
                "virtuoso-bridge-lite does not check what arrived."),
        (INK_2, "‡ Bifrost puts a checksum on every SKILL call, checked before it is evaluated."),
        *[(INK_2, _split_note(sp, rtt)) for rtt in rtts for sp in splits(comp, rtt)]])
    out = _svg(FIG_W, y - 8, "fig-winners", title,
               "Eight tasks against two conditions; each cell names the fastest tool, in its "
               "colour, and how many times faster it was than the next. " + ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def speed_figure(comp: dict, rtt: int, path: Path, ops: tuple = FILE_OPS) -> None:
    """How long each task took under one condition: a panel per task, a bar per tool."""
    skill = ops == SKILL_OPS
    left, label_r, base, bar_max = 16, 146, 154, 300
    where = f"Over a network ({rtt} ms round trip)" if rtt else "On one machine (loopback)"
    title = f"{where}: how long {'SKILL calls' if skill else 'commands and files'} took"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>Median of the attempts, each tool on its "
            "default path. Shorter is faster.</text>",
            (f"<text x='{left}' y='70' fill='{INK}'>Against a stand-in Virtuoso, not a real one. "
             f"<tspan fill='{INK_2}'>Each task has its own scale.</tspan></text>" if skill else
             f"<text x='{left}' y='70' fill='{INK_2}'>Each task has its own scale.</text>")]
    y = 84
    desc = []
    checksums = []
    for op in ops:
        r = race(comp, rtt, op)
        tools = [t for t in TOOLS if r["times"].get(t) is not None]
        y += 22
        body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>"
                    f"{_esc(TASKS[op])}" + (f"<tspan font-weight='normal' fill='{INK_2}'>: "
                                            "no clear winner</tspan>" if r["unclear"] else "")
                    + "</text>")
        top_v = max(r["times"][t] for t in tools)
        body.append(f"<line x1='{base}' x2='{base}' y1='{y + 8}' y2='{y + 8 + 24 * len(tools)}' "
                    f"stroke='{HAIR}'/>")
        for j, tool in enumerate(tools):
            cy = y + 20 + j * 24
            v = r["times"][tool]
            body.append(f"<text x='{label_r}' y='{cy + 4.5:.1f}' text-anchor='end' "
                        f"fill='{INK}'>{tool}</text>")
            length = max(3.0, bar_max * v / top_v)
            y0 = cy - 7
            x2 = base + length
            mark = _mark(r, tool)
            if any(sp["op"] == op and sp["tool"] == tool for sp in splits(comp, rtt)):
                mark += " §"
            won = tool == r["winner"] and not r["unclear"]
            verdict = ("" if r["unclear"] else "fastest" if won else
                       f"{_x(v / r['times'][r['winner']])} slower")
            said = verdict or "no clear winner"
            tip = f"{tool}, {_esc(TASKS[op][0].lower() + TASKS[op][1:])}: {_ms(v)} ms, {said}"
            parts = r["parts"][tool]
            if "checksum_ms" in parts:
                checksums.append(parts["checksum_ms"])
            if tool in r["checked"] and parts.get("transfer_ms") and parts.get("verify_ms"):
                # The transfer solid, a 2 px gap, then the check as a light wash.
                share = parts["transfer_ms"] / (parts["transfer_ms"] + parts["verify_ms"])
                xs = base + length * share
                body.append(f"<rect x='{base}' y='{y0:.1f}' width='{max(1.0, xs - base - 1):.1f}' "
                            f"height='14' fill='{TOOL_COLOURS[tool]}'><title>{tip}: transfer "
                            f"{_ms(parts['transfer_ms'])} ms</title></rect>")
                body.append(f"<path d='{_rounded_bar(xs + 1, y0, x2 - xs - 1)}' "
                            f"fill='{TOOL_COLOURS[tool]}' fill-opacity='0.35'><title>{tip}: check "
                            f"{_ms(parts['verify_ms'])} ms</title></path>")
            else:
                body.append(f"<path d='{_rounded_bar(base, y0, length)}' "
                            f"fill='{TOOL_COLOURS[tool]}'><title>{tip}</title></path>")
            weight = " font-weight='bold'" if won else ""
            tag = INK if won else INK_2
            body.append(f"<text x='{x2 + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                        f"{_ms(v)} ms{mark}" + (f" <tspan fill='{tag}'{weight}>{verdict}</tspan>"
                                                if verdict else "") + "</text>")
            desc.append(f"{TASKS[op]}, {tool}: {_ms(v)} ms, {said}")
        y += 8 + 24 * len(tools)
    y += 34
    _legend(body, left, y, TOOLS if skill else RACERS)
    if skill:
        notes = [(INK_2, f"‡ Bifrost puts a checksum on every call: {_ms(st.median(checksums))} ms "
                         "on the client here. The far\nside checks it before evaluating; here the "
                         "stand-in did, so that cost is not timed.")]
        notes += [(INK_2, _split_note(sp, rtt)) for sp in splits(comp, rtt)]
    else:
        notes = [(INK_2, "† Bifrost reads every upload back and checks its hash; "
                         "virtuoso-bridge-lite\ndoes not. Its bar shows the transfer (solid) "
                         "and the check (light).")]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, f"fig-{'skill' if skill else 'speed'}-{rtt}", title,
               ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def capability_table() -> str:
    rows = [
        ("Run commands on the server", "yes", "yes [1, 2]", "no [3, 4]"),
        ("Move files", "yes, and checks each upload arrived", "yes [1, 2]", "no [3, 4]"),
        ("Call SKILL", "yes: through its SKILL relay over SSH or the TCP relay, else typed "
         "into the CIW", "yes, through a daemon over an SSH tunnel, or over the network "
         "[1, 2]",
         "yes, through an IPC server over a socket [3, 4]"),
        ("Works with nothing but a VNC desktop", "yes",
         "no: needs SSH, or the network open to its daemon [1, 2]",
         "no: needs a socket the client can reach [3, 4]"),
        ("Runs a server inside Virtuoso", "no: its SKILL relay's helper passes calls through "
         "two named pipes and listens on nothing",
         "yes, a daemon loaded from the CIW, on 127.0.0.1, or on the network where set "
         "to [1, 2]",
         "yes, an IPC server loaded into Virtuoso [3, 4]"),
        ("Simulation and sizing it ships", "OCEAN, Maestro, corners, Monte Carlo, "
         "two optimisers, high-sigma yield", "Maestro, Spectre with PSF parsing, an "
         "optimizer workflow [1, 2]", "none stated [3, 4]"),
        ("Licence", "Apache-2.0", "MIT [1]", "LGPL-3.0 [3]"),
    ]
    lines = ["| | Bifrost | virtuoso-bridge-lite | skillbridge |", "|---|---|---|---|"]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    refs = "\n".join(f"[{k}] {u}" for k, u in SOURCES.items())
    return "\n".join(lines) + "\n\n" + refs.replace("\n", "  \n")


def _said(names: list[str]) -> str:
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def competitor_section(comp: dict, n: int) -> str:
    env, tools = comp["environment"], comp["tools"]
    rtts = [c["rtt_ms"] for c in comp["conditions"]]
    far = max(rtts)
    total = sum(r["n"] for r in comp["rows"])
    wrong = sum(r["errors"] for r in comp["rows"])
    commits = ", ".join(f"{t} {tools[t]['commit'][:7]}" for t in TOOLS)
    net = {op: race(comp, far, op) for op in FILE_OPS + SKILL_OPS}
    loop = {op: race(comp, 0, op) for op in FILE_OPS + SKILL_OPS}
    up = net["upload_100kB"]["parts"]["Bifrost"]
    vbl_up = net["upload_100kB"]["times"]["virtuoso-bridge-lite"]

    def bif(rtt: int, op: str, how: str) -> float | None:
        return (_comp_row(comp, rtt, op, "Bifrost", how) or {}).get("median_ms")

    # Commands and files: Bifrost against virtuoso-bridge-lite.
    b_net = [PHRASES[op] for op in FILE_OPS if net[op]["winner"] == "Bifrost"]
    v_net = [PHRASES[op] for op in FILE_OPS if net[op]["winner"] != "Bifrost"]
    files = "**Commands and files.** Over a network, "
    files += (f"Bifrost was faster than virtuoso-bridge-lite at {_said(b_net)}" if b_net else
              f"virtuoso-bridge-lite was faster than Bifrost at {_said(v_net)}")
    if b_net and v_net:
        files += f"; virtuoso-bridge-lite at {_said(v_net)}"
    if net["upload_100kB"]["winner"] != "Bifrost" and up.get("transfer_ms", vbl_up) < vbl_up:
        files += (f". Bifrost's upload transfer alone ({_ms(up['transfer_ms'])} ms) was "
                  f"quicker than virtuoso-bridge-lite's whole upload ({_ms(vbl_up)} ms); "
                  "Bifrost then reads the file back to check it arrived intact, and "
                  "virtuoso-bridge-lite does not")
    files += "."
    flips = [op for op in FILE_OPS if loop[op]["winner"] != net[op]["winner"]]
    if flips:
        files += (" On one machine, where the network costs nothing, " + _said(
            [f"{loop[op]['winner']} was faster at {PHRASES[op]}" for op in flips]) + ".")

    # SKILL calls: all three.
    wins: dict[str, list[str]] = {}
    for op in SKILL_OPS:
        if not net[op]["unclear"]:
            wins.setdefault(net[op]["winner"], []).append(PHRASES[op])
    skill = "**SKILL calls.** Over a network, " + "; ".join(
        f"{t} was fastest at {_said(p)}" for t, p in wins.items()) + "."
    open_ = [PHRASES[op] for op in SKILL_OPS if net[op]["unclear"]]
    if open_:
        said = _said(open_)
        skill += f" {said[0].upper() + said[1:]} had no clear winner."
    small = net["skill_small"]["times"]
    skill += (f" A short call took {_ms(small['Bifrost'])} ms through Bifrost's relay, "
              f"{_ms(small['skillbridge'])} ms through skillbridge and "
              f"{_ms(small['virtuoso-bridge-lite'])} ms through virtuoso-bridge-lite.")
    beat = [PHRASES[op] for op in SKILL_OPS
            if net[op]["times"]["Bifrost"] < net[op]["times"]["virtuoso-bridge-lite"]]
    if len(beat) == len(SKILL_OPS):
        skill += " Bifrost was faster than virtuoso-bridge-lite at all four."
    elif beat:
        skill += f" Bifrost was faster than virtuoso-bridge-lite at {_said(beat)}."
    # A tool whose times fall into two groups: its median says less than usual.
    for sp in splits(comp, far):
        lo, hi, op, tool = sp["lo"], sp["hi"], sp["op"], sp["tool"]
        skill += (f" {tool}'s {PHRASES[op]} fell into two groups: {len(lo)} of {sp['n']} "
                  f"took {_ms(lo[0])} to {_ms(lo[-1])} ms and {len(hi)} took {_ms(hi[0])} to "
                  f"{_ms(hi[-1])} ms, so its median ({_ms(sp['median'])} ms) depends on how "
                  "many calls land in the slow group.")
        others = {t: v for t, v in net[op]["times"].items() if t != tool and v}
        quicker = [t for t, v in others.items() if lo[-1] < v]
        if quicker:
            skill += (" Its quick calls were faster than " + _said(
                [f"{t}'s median ({_ms(others[t])} ms)" for t in quicker]) + ".")
    big = net["skill_1MB"]["times"]
    tcp_big = bif(far, "skill_1MB", "SKILL relay over the TCP relay (TLS)")
    if max(big, key=big.get) == "Bifrost" and tcp_big:
        skill += (f" With a 1 MB answer Bifrost was the slowest of the three "
                  f"({_ms(big['Bifrost'])} ms, against {_ms(big['virtuoso-bridge-lite'])} ms for "
                  f"virtuoso-bridge-lite and {_ms(big['skillbridge'])} ms for skillbridge): "
                  "agent.il prints a value as lines 108 characters wide, and the relay's shell "
                  "helper passes them on one line at a time. The connection is not the cause: "
                  f"over the TCP relay the same answer took {_ms(tcp_big)} ms.")

    tcp = {op: bif(far, op, "TCP relay (TLS)") for op in FILE_OPS}
    tcp_small = bif(far, "skill_small", "SKILL relay over the TCP relay (TLS)")
    closed = ""
    if all(tcp.values()) and tcp_small:
        closed = (f"\n\n**Where SSH is closed.** Bifrost's TCP relay, started only when asked "
                  f"for, carried the same tasks over the same {far} ms round trip: a command in "
                  f"{_ms(tcp['shell'])} ms, a 1 MB download in {_ms(tcp['download_1MB'])} ms, a "
                  f"checked 100 kB upload in {_ms(tcp['upload_100kB'])} ms and a short SKILL call "
                  f"in {_ms(tcp_small)} ms. It is in the table at the end rather than in the "
                  "pictures, which compare each tool's default path where SSH is open.")
    # The run before the relay's fix, kept to show what the fix changed.
    before = _load("competitors_before_relay_fix.json")
    fixed = ""
    if before:
        def big(data: dict, rtt: int) -> float | None:
            return (_default_row(data, rtt, "skill_1MB", "Bifrost") or {}).get("median_ms")
        if big(before, far) and big(comp, far):
            fixed = (
                "- **Bifrost's SKILL relay was slow with big answers, and is fixed.** The "
                "relay's shell helper copied Virtuoso's answer with the shell's `read`, one "
                "byte per system call; it now copies a long answer with `head`, in blocks, "
                "and Bifrost's line readers no longer copy the rest of a buffer for each "
                "line. The stand-in had a fault of its own that only Bifrost's answers met: "
                "it cut them into 108-column lines in quadratic time, and is fixed too. "
                f"Together, a 1 MB answer over the network went from {_ms(big(before, far))} ms "
                f"(the run at {before['tools']['Bifrost']['commit'][:7]}) to "
                f"{_ms(big(comp, far))} ms, and on one machine from {_ms(big(before, 0))} ms "
                f"to {_ms(big(comp, 0))} ms.\n")
    # The run before the short-call fix (the bridge's cat, the journal's syncs).
    before_short = _load("competitors_before_short_fix.json")
    if before_short:
        def small(data: dict, rtt: int, tool: str = "Bifrost") -> float | None:
            return (_default_row(data, rtt, "skill_small", tool) or {}).get("median_ms")
        if small(before_short, far) and small(comp, far):
            fixed += (
                "- **Bifrost's short SKILL call was slower than it needed to be.** The relay's "
                "bridge started a `cat` for every call to copy the answer, and the journal "
                "synced each of the call's two records to the disk before the call returned: "
                "each cost about a millisecond. The bridge now copies a short answer itself "
                "and sends it in one write, and the journal is synced by a background thread "
                "(a crash of Bifrost loses nothing; a power cut in that moment can lose the "
                "last records). A short call over the network went from "
                f"{_ms(small(before_short, far))} ms (the run at "
                f"{before_short['tools']['Bifrost']['commit'][:7]}) to {_ms(small(comp, far))} ms, "
                f"and on one machine from {_ms(small(before_short, 0))} ms to "
                f"{_ms(small(comp, 0))} ms.")
            sb = small(comp, far, "skillbridge")
            if sb and sb < small(comp, far):
                fixed += (
                    f" skillbridge still answers a short call sooner ({_ms(sb)} ms): its tunnel "
                    "is OpenSSH's own client, written in C, where Bifrost's default connection is "
                    "paramiko, written in Python; and its helper listens on a socket inside "
                    "Virtuoso, where Bifrost, which listens on nothing, passes each call through "
                    "one more process.")
            fixed += "\n"
    # The run before the TCP relay sent each frame at once (TCP_NODELAY).
    before_nodelay = _load("competitors_before_nodelay.json")
    if before_nodelay:
        def opened(data: dict, rtt: int) -> float | None:
            return (_comp_row(data, rtt, "connect_skill", "Bifrost",
                              "SKILL relay over the TCP relay (TLS)") or {}).get("median_ms")
        if opened(before_nodelay, far) and opened(comp, far):
            fixed += (
                "- **Bifrost's TCP relay waited about 40 ms where it should not have, and is "
                "fixed.** Small writes in a row were held back by Nagle's algorithm until the "
                "far end's delayed acknowledgement came, about 40 ms later: when the relay was "
                "opened, and on answers of 20 to 70 kB. Both ends now send each frame at once "
                "(`TCP_NODELAY`). Opening the TCP relay and making the first SKILL call over "
                f"the network went from {_ms(opened(before_nodelay, far))} ms (the run at "
                f"{before_nodelay['tools']['Bifrost']['commit'][:7]}) to "
                f"{_ms(opened(comp, far))} ms, and on one machine from "
                f"{_ms(opened(before_nodelay, 0))} ms to {_ms(opened(comp, 0))} ms. A 20 kB "
                "answer on one machine, measured apart, went from 44.4 ms to 2.3 ms.\n")
    ck = [p["checksum_ms"] for r in comp["rows"] if r["tool"] == "Bifrost"
          for p in [r.get("parts") or {}] if "checksum_ms" in p]
    sha = [p["client_sha256_ms"] for r in comp["rows"] if r["tool"] == "Bifrost"
           for p in [r.get("parts") or {}] if "client_sha256_ms" in p]
    return f"""## {n}. Against virtuoso-bridge-lite and skillbridge: commands, files and SKILL calls

Where a site allows SSH, Bifrost runs commands, moves files and, through its
SKILL relay, calls SKILL over it. virtuoso-bridge-lite does all three over
SSH; skillbridge calls SKILL only, through a socket forwarded over SSH. So
the three are compared here, each through its own published code,
unmodified, on one SSH server: on one machine (loopback) and over a network
with a {far} ms round trip.

**The SKILL numbers are against a stand-in Virtuoso, not a real one.**
There is no Virtuoso on the benchmark machine: a small program plays
Virtuoso's part of each tool's pipe and answers every call at once. So the
SKILL times are each tool's own path to Virtuoso and back, not Virtuoso's
evaluation, and Bifrost's SKILL relay has never run against a real Virtuoso.

{files}

{skill}{closed}

![Bifrost, virtuoso-bridge-lite and skillbridge: who is faster](figures/competitors_winners.svg)

*Who was fastest at each task, on one machine and over a network, and by how
many times against the next tool. skillbridge carries SKILL only. Hover a
cell for every tool's time.*

![Over a network: how long commands and files took](figures/competitors_network.svg)

*Commands and files over a network ({far} ms round trip): a panel per task,
shorter is faster. The fastest bar is marked; each other says how many times
slower it was. Bifrost's upload bar shows the transfer (solid) and the check
(light).*

![Over a network: how long SKILL calls took](figures/competitors_skill_network.svg)

*SKILL calls over the same network, answered by a stand-in Virtuoso, not a
real one: each tool's own path to Virtuoso and back.*

![On one machine: how long commands and files took](figures/competitors_loopback.svg)

*Commands and files on one machine (loopback), where the network costs
nothing and each tool's own overhead shows.*

![On one machine: how long SKILL calls took](figures/competitors_skill_loopback.svg)

*SKILL calls on one machine (loopback), against the same stand-in Virtuoso.*

### What each tool can do

{capability_table()}

### How it was measured

- **Same server, same conditions.** {commits}, each through its own code,
  against one OpenSSH server, the same account and key. The {far} ms round
  trip came from `delay.py`, a proxy in front of the SSH server ({far // 2} ms
  each way) that every tool's traffic went through, tunnels included; a
  second one sat in front of Bifrost's TCP relay. It adds latency only, not
  limited bandwidth or loss.
- **A stand-in for Virtuoso.** `standin.py` starts each tool's own helper the
  way the tool's SKILL file does (virtuoso-bridge-lite's daemon, skillbridge's
  IPC server, Bifrost's `ag_relay.sh serve`) and answers every call at once
  with a fixed value. For Bifrost it also does agent.il's part of the
  protocol: it checks each call's checksum and prints the answer as lines 108
  characters wide.
- **Every answer checked.** Command output, the SHA-256 of every file moved
  and the exact reply of every SKILL call: {wrong} wrong in {total:,} timed
  operations. A Bifrost call that fell back to typing into the CIW would have
  failed, so every Bifrost SKILL time went through the relay. The pictures
  show medians of 10 or 30 attempts.
- **What Bifrost's checks cost.** Over SSH, Bifrost reads every upload back
  and compares its hash; over the network that is {_ms(up['transfer_ms'])} ms
  of transfer and {_ms(up['verify_ms'])} ms of checking. Over the TCP relay the
  far side hashes the file on disk and returns the hash in the same reply;
  the client's half took {_ms(st.median(sha))} ms. Every SKILL call carries a
  checksum of its expression, checked before it is evaluated: {_ms(st.median(ck))} ms
  on the client. The far side's check was done by the stand-in, so its cost
  inside Virtuoso is not measured.
- **Default paths.** The pictures use each tool's default way of working:
  Bifrost's paramiko connection, with its SKILL relay over it;
  virtuoso-bridge-lite's OpenSSH with ControlMaster, and its tunnel and
  daemon for SKILL; skillbridge's Unix socket, forwarded with `ssh -N -L`.
  The other ways (Bifrost over the `ssh` binary and over the TCP relay,
  virtuoso-bridge-lite's paramiko backend, skillbridge over TCP) are in the
  table below.
- **The machine.** {env['machine']}. Python {env['python']},
  paramiko {env['paramiko']}, {env['openssh'].split(',')[0]}.

### Found while measuring

{fixed}- Bifrost's own checked upload was slow and is fixed: unpipelined SFTP
  writes, a new SFTP channel per call, and a remote checksum that stalled
  the next write. A file under a megabyte is now read back over the same
  channel and hashed here.
- virtuoso-bridge-lite's paramiko backend refuses
  `StrictHostKeyChecking yes`, because OpenSSH 9.6 reports that setting as
  `true`. The harness leaves the option at its default.

### Every measurement

Every path of every tool: median, with the fastest and slowest attempt, in
milliseconds; the fastest median of each task in bold.

{competitor_measured_table(comp)}

† Checked: Bifrost reads the file back and compares its hash; over the TCP
relay, the far side returns the hash of the file on disk in its reply.
‡ Checksummed: the SKILL expression carries a checksum, checked before it
is evaluated.{SPLIT_KEY if any(splits(comp, r) for r in rtts) else ""}

### How to run it again

The SSH server, as set up for this run (its cores kept apart from the
client's):

```
apt-get install -y openssh-server openssh-client
useradd -m eda
ssh-keygen -t ed25519 -N "" -f /root/.ssh/bench_key
install -d -m700 -o eda -g eda /home/eda/.ssh
install -m600 -o eda -g eda /root/.ssh/bench_key.pub /home/eda/.ssh/authorized_keys
ssh-keygen -A && mkdir -p /run/sshd
taskset -c 2,3 /usr/sbin/sshd -p 2222 -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no \\
    -o PermitRootLogin=no -o AllowUsers=eda
mkdir -p /opt/bench && cd /opt/bench
git clone https://github.com/Arcadia-1/virtuoso-bridge-lite && git -C virtuoso-bridge-lite checkout {tools['virtuoso-bridge-lite']['commit'][:7]}
git clone https://github.com/unihd-cag/skillbridge && git -C skillbridge checkout {tools['skillbridge']['commit'][:7]}
python3 -m venv venv && venv/bin/pip install -e ./skillbridge -e ./virtuoso-bridge-lite -e "<bifrost>/server[ssh]"
```

Then, from the repository, on an otherwise idle machine (about 4 minutes on
four cores). The harness copies Bifrost's relay scripts to the account and
starts them itself:

```
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/competitors/bench.py \\
    --vbl /opt/bench/virtuoso-bridge-lite --skillbridge /opt/bench/skillbridge \\
    --key /root/.ssh/bench_key
```"""


# ------------------------------------------------------------ the task race
#: Each tool's ways, in the order the picture and the table show them.
RACE_LANES = (("Bifrost", "one"), ("Bifrost", "pipelined"), ("Bifrost", "merged"),
              ("virtuoso-bridge-lite", "one"), ("virtuoso-bridge-lite", "merged"),
              ("skillbridge", "one"), ("skillbridge", "merged"))
WAY_NAMES = {"one": "one at a time", "pipelined": "pipelined", "merged": "merged by hand"}
RACE_TASKS = {"review": "Review a cell", "resize": "Resize a differential pair",
              "fifty": "Fifty independent short calls",
              "review_no_ssh": "Review a cell, SSH closed"}
#: How each tool runs a task with SSH closed, as the picture and table say it.
NO_SSH_HOW = {"Bifrost": "its TCP relay",
              "virtuoso-bridge-lite": "its daemon over the network"}


def _ssh_tasks(tasks: dict) -> list[str]:
    return [n for n, t in tasks["tasks"].items() if t.get("ssh", True)]


def _cannot(tasks: dict, task: str) -> dict:
    """Tools with no row for *task*, and why."""
    return tasks.get("cannot", {}).get(task, {})


def _task_row(tasks: dict, rtt: int, task: str, tool: str, way: str) -> dict | None:
    return next((r for r in tasks["rows"] if (r["rtt_ms"], r["task"], r["tool"], r["way"])
                 == (rtt, task, tool, way)), None)


def _far(tasks: dict) -> int:
    return max(c["rtt_ms"] for c in tasks["conditions"])


def _paid(tasks: dict, task: str, tool: str, way: str) -> float | None:
    """Round trips a task paid, measured: its extra time over the delayed link
    against loopback, divided by the round trip added."""
    near, far = _task_row(tasks, 0, task, tool, way), _task_row(tasks, _far(tasks), task, tool, way)
    if not near or not far or not _far(tasks):
        return None
    return (far["median_ms"] - near["median_ms"]) / _far(tasks)


def _bytes(n: int) -> str:
    return f"{n // 1000} kB" if n >= 1000 else f"{n} B"


def _shape(task: dict) -> str:
    waves = task["waves"]
    calls = sum(map(len, waves))
    return f"{calls} calls in {len(waves)} wave{'s' if len(waves) > 1 else ''}"


def _wave_text(wave: list[dict]) -> str:
    sizes = {c["answer_bytes"] for c in wave}
    if len(wave) <= 2:
        return "; ".join(f"{c['call']} ({_bytes(c['answer_bytes'])})" for c in wave)
    each = f"{_bytes(sizes.pop())} each" if len(sizes) == 1 else "sizes vary"
    return f"{len(wave)} calls like \"{wave[0]['call']}\" ({each})"


def task_rows(tasks: dict) -> list[dict]:
    out = []
    for name in tasks["tasks"]:
        for tool, way in RACE_LANES:
            for c in tasks["conditions"]:
                r = _task_row(tasks, c["rtt_ms"], name, tool, way)
                if r:
                    out.append({k: r[k] for k in ("rtt_ms", "task", "tool", "way", "requests",
                                                  "waits", "n", "median_ms", "min_ms",
                                                  "max_ms", "errors")})
    return out


def task_race_figure(tasks: dict, path: Path) -> None:
    """Whole tasks over the delayed link: a panel per task, a bar per tool and way."""
    far = _far(tasks)
    left, way_x, base, bar_max = 16, 168, 278, 250
    title = f"Over a network ({far} ms round trip): how long whole tasks took"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>Median of {tasks['repeats']} runs of each "
            "task, the same calls through every tool. Shorter is faster.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Against a stand-in Virtuoso, not a real one. "
            f"<tspan fill='{INK_2}'>Each task has its own scale.</tspan></text>"]
    y, desc = 84, []
    for name, task in tasks["tasks"].items():
        lanes = [(t, w) for t, w in RACE_LANES if _task_row(tasks, far, name, t, w)]
        y += 24
        body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>"
                    f"{_esc(RACE_TASKS.get(name, name))}<tspan font-weight='normal' "
                    f"fill='{INK_2}'>: {_shape(task)}</tspan></text>")
        if not task.get("ssh", True):
            y += 18
            body.append(f"<text x='{left}' y='{y}' fill='{INK_2}'>"
                        + _esc("; ".join(f"{t} through {h}" for t, h in NO_SSH_HOW.items()))
                        + ".</text>")
        top_v = max(_task_row(tasks, far, name, t, w)["median_ms"] for t, w in lanes)
        body.append(f"<line x1='{base}' x2='{base}' y1='{y + 8}' y2='{y + 8 + 24 * len(lanes)}' "
                    f"stroke='{HAIR}'/>")
        shown = None
        for j, (tool, way) in enumerate(lanes):
            cy = y + 20 + j * 24
            r = _task_row(tasks, far, name, tool, way)
            v, paid = r["median_ms"], _paid(tasks, name, tool, way)
            if tool != shown:
                body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{tool}</text>")
                shown = tool
            body.append(f"<text x='{way_x}' y='{cy + 4.5:.1f}' fill='{INK_2}'>"
                        f"{WAY_NAMES[way]}</text>")
            length = max(3.0, bar_max * v / top_v)
            trips = (f", {paid:.0f} trip{'' if round(paid) == 1 else 's'}"
                     if paid is not None else "")
            tip = f"{tool}, {WAY_NAMES[way]}: {_ms(v)} ms{trips}"
            body.append(f"<path d='{_rounded_bar(base, cy - 7, length)}' "
                        f"fill='{TOOL_COLOURS[tool]}'><title>{_esc(tip)}</title></path>")
            body.append(f"<text x='{base + length + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                        f"{_ms(v)} ms<tspan fill='{INK_2}'>{trips}</tspan></text>")
            desc.append(f"{RACE_TASKS.get(name, name)}, {tip}")
        for k, tool in enumerate(_cannot(tasks, name)):
            cy = y + 20 + (len(lanes) + k) * 24
            body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{tool}</text>")
            body.append(f"<text x='{way_x}' y='{cy + 4.5:.1f}' fill='{INK_2}'>cannot "
                        "connect: it listens on localhost only</text>")
            desc.append(f"{RACE_TASKS.get(name, name)}, {tool} cannot connect")
        y += 8 + 24 * (len(lanes) + len(_cannot(tasks, name)))
    y += 34
    _legend(body, left, y)
    notes = [(INK_2, f"Trips: round trips the task paid, measured: its extra time at {far} ms "
                     f"over loopback,\ndivided by {far} ms."),
             (INK_2, "Merged by hand: each wave rewritten into one SKILL expression that returns "
                     "a list;\nany tool can carry it. Pipelined: Bifrost sends a wave's calls "
                     "together, each still\nits own call with its own checksum and status."),
             (INK_2, STAND_IN)]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, "fig-tasks", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def task_race_table(tasks: dict) -> str:
    far = _far(tasks)
    lines = ["| Task | Tool | Way | SKILL expressions | Waits for an answer | Loopback | "
             f"{far} ms round trip | Round trips paid | Runs with an error |",
             "|---|---|---|---|---|---|---|---|---|"]
    for name in tasks["tasks"]:
        for tool, way in RACE_LANES:
            near, r = _task_row(tasks, 0, name, tool, way), _task_row(tasks, far, name, tool, way)
            if not r:
                continue
            paid = _paid(tasks, name, tool, way)
            errors = (near["errors"] if near else 0) + r["errors"]
            runs = (near["n"] if near else 0) + r["n"]
            label = tool if tasks["tasks"][name].get("ssh", True) else \
                f"{tool} ({NO_SSH_HOW.get(tool, r['how'])})"
            lines.append(f"| {RACE_TASKS.get(name, name)} | {label} | {WAY_NAMES[way]} | "
                         f"{r['requests']} | {r['waits']} | "
                         + (f"{_ms(near['median_ms'])} ms" if near else "-")
                         + f" | {_ms(r['median_ms'])} ms | "
                         + (f"{paid:.1f}" if paid is not None else "-")
                         + f" | {errors} of {runs} |")
        for tool in _cannot(tasks, name):
            lines.append(f"| {RACE_TASKS.get(name, name)} | {tool} | cannot connect | "
                         "- | - | - | - | - | - |")
    return "\n".join(lines)


def _pipelined_how(tasks: dict) -> str:
    """What the pipelined runs went through: the skill_batch tool's code, or,
    in a run made before it existed, the race's own copy of the same steps."""
    if tasks.get("pipelined_via") == "Ciw.run_many":
        text = ("Pipelined, each wave went through `Ciw.run_many`, the code of the "
                "`skill_batch` tool that offers it to agents.")
    else:
        text = ("This run came before the `skill_batch` tool that offers pipelining to "
                "agents: its pipelined waves went through the race's own copy of the "
                "steps the tool's `Ciw.run_many` takes (each call vetted, checksummed "
                "and journalled as `Ciw.run` does, all sent with "
                "`SkillRelay.call_many`).")
    return textwrap.fill(text, 75, break_on_hyphens=False)


def task_race_section(tasks: dict, n: int, comp_n: int | None) -> str:
    far, env = _far(tasks), tasks["environment"]
    commit = tasks["tools"]["Bifrost"]["commit"][:7]
    dirty = tasks["tools"]["Bifrost"].get("uncommitted_changes")

    def ms(task: str, tool: str, way: str) -> float:
        return _task_row(tasks, far, task, tool, way)["median_ms"]

    def x(a: float, b: float) -> str:
        return _x(a / b)

    plan = ["| Task | Wave | Calls (assumed answer size) |", "|---|---|---|"]
    seen: dict = {}
    for name, task in tasks["tasks"].items():
        key = json.dumps(task["waves"])
        if key in seen:                     # the same calls, another way in
            plan.append(f"| {RACE_TASKS.get(name, name)} | all | the same calls as "
                        f"{RACE_TASKS.get(seen[key], seen[key]).lower()} |")
            continue
        seen[key] = name
        for k, wave in enumerate(task["waves"], 1):
            plan.append(f"| {RACE_TASKS.get(name, name) if k == 1 else ''} | {k} | "
                        f"{_wave_text(wave)} |")
    wrong = sum(r["errors"] for r in tasks["rows"])
    runs = sum(r["n"] for r in tasks["rows"])
    b1, v1, s1 = (ms("review", t, "one") for t in TOOLS)
    bm, vm, sm = (ms("review", t, "merged") for t in TOOLS)
    bp, bp2 = ms("review", "Bifrost", "pipelined"), ms("resize", "Bifrost", "pipelined")
    bm2 = ms("resize", "Bifrost", "merged")
    f1, fp, fm = (ms("fifty", "Bifrost", w) for w in ("one", "pipelined", "merged"))
    v_calls = sum(map(len, tasks["tasks"]["fifty"]["waves"]))
    v_trips = _paid(tasks, "fifty", "virtuoso-bridge-lite", "one")
    b_trips = _paid(tasks, "fifty", "Bifrost", "one")
    met = "met" if fp < 60 else "not met"
    names = _ssh_tasks(tasks)
    best = {name: min((ms(name, t, w), t, w) for t, w in RACE_LANES
                      if _task_row(tasks, far, name, t, w)) for name in names}
    winners = {(t, w) for _, t, w in best.values()}
    if len(winners) == 1:
        t, w = winners.pop()
        fastest = f"The fastest run of every task was {t}'s, {WAY_NAMES[w]}."
    else:
        fastest = "The fastest runs: " + "; ".join(
            f"{RACE_TASKS.get(n, n).lower()}, {t} {WAY_NAMES[w]} ({_ms(v)} ms)"
            for n, (v, t, w) in best.items()) + "."
    def at_best(name: str, tool: str) -> float:
        return min(ms(name, t, w) for t, w in RACE_LANES
                   if t == tool and _task_row(tasks, far, name, t, w))
    bs_gap = max(abs(at_best(n, "Bifrost") - at_best(n, "skillbridge")) for n in names)
    v_ratio = [at_best(n, "virtuoso-bridge-lite") / best[n][0] for n in names]
    p_gap = [ms(n, "Bifrost", "pipelined") - best[n][0] for n in names]
    gaps = [ms(n, "Bifrost", w) / ms(n, "skillbridge", w) - 1
            for n in names for w in ("one", "merged")]
    closed = "review_no_ssh" in tasks["tasks"]
    if closed:
        review_calls = sum(map(len, tasks["tasks"]["review_no_ssh"]["waves"]))
        nb1, nbm, nbp = (ms("review_no_ssh", "Bifrost", w) for w in ("one", "merged", "pipelined"))
        nv1, nvm = (ms("review_no_ssh", "virtuoso-bridge-lite", w) for w in ("one", "merged"))
        nv_trips = _paid(tasks, "review_no_ssh", "virtuoso-bridge-lite", "one") / review_calls
        tv_trips = _paid(tasks, "review", "virtuoso-bridge-lite", "one") / review_calls
        tcp_gap = max(abs(ms("review_no_ssh", "Bifrost", w) - ms("review", "Bifrost", w))
                      for w in ("one", "merged", "pipelined"))
        cannot = " and ".join(_cannot(tasks, "review_no_ssh"))
        cannot = f" {cannot} could not connect." if cannot else ""
        closed_reading = f"""

**With SSH closed.** Over {far} ms, one call at a time, the review took
Bifrost {_ms(nb1)} ms through its TCP relay and virtuoso-bridge-lite
{_ms(nv1)} ms straight to its daemon ({x(nv1, nb1)} as long): about
{nv_trips:.1f} round trips a call, against {tv_trips:.1f} through its tunnel. Merged by
hand, Bifrost took {_ms(nbm)} ms and virtuoso-bridge-lite {_ms(nvm)} ms; pipelined,
Bifrost took {_ms(nbp)} ms. Bifrost's times through its TCP relay were within
{_ms(tcp_gap)} ms of its times over SSH.{cannot}"""
        closed_setup = """

The review was run once more with SSH closed (task 5 in `ROADMAP.md`), where
the network between the two machines is still open: Bifrost through its TCP
relay (TLS, its certificate pinned), virtuoso-bridge-lite straight to its
daemon over the network (`VB_DAEMON_LISTEN_ALL=1`, no tunnel). On the rig the
daemon is on 127.0.0.1 and `delay.py` stands in for the network. That client
opens a TCP connection per call, so the delay in front of it also charges
each connection its handshake (`--handshake`); every other connection is
opened before the clock starts. skillbridge cannot connect: its server
listens on localhost or a Unix socket only."""
        vcommit = tasks["tools"]["virtuoso-bridge-lite"]["commit"][:7]
        closed_limits = f"""
Bifrost's ssh-binary path was not raced. With SSH closed, neither tool's
setup is timed: Bifrost's TCP relay is typed in
through the VNC terminal and its certificate read off the screen
(`tcp_relay("start")`); virtuoso-bridge-lite's daemon has to be set to listen
on the network. Its frames are signed (HMAC) but not encrypted: there is no
TLS in its source at {vcommit}. The TCP relay is TLS with a pinned
certificate. Where nothing but the VNC desktop reaches the server, Bifrost
types each call into the CIW and neither other tool connects; the rig has no
CIW, so that case is not timed."""
        closed_caption = (" The review with SSH closed: Bifrost through its TCP relay,\n"
                          "virtuoso-bridge-lite straight to its daemon; skillbridge cannot "
                          "connect.")
    else:
        closed_reading = closed_setup = closed_caption = ""
        closed_limits = (" Only Bifrost's default path was raced; over its TCP relay, "
                         "`call_many` sends one call at a time.")
    span = f"{100 * min(map(abs, gaps)):.0f} to {100 * max(map(abs, gaps)):.0f} %"
    same = (f"Run the same way, skillbridge was ahead of Bifrost at every task, by {span}."
            if all(g > 0 for g in gaps) else
            f"Run the same way, Bifrost was ahead of skillbridge at every task, by {span}."
            if all(g < 0 for g in gaps) else
            f"Run the same way, Bifrost and skillbridge were within {span} of each other, "
            "each ahead at some tasks.")
    where = f"section {comp_n}" if comp_n else "the competitor benchmark"
    return f"""## {n}. The task race (scripted): whole tasks, not single calls

**Question.** An agent does not make one SKILL call; it makes a task's
worth, and many of them do not depend on each other. How long does a whole
task take through each tool, and how many round trips does it pay? This is
the scripted mode of the task race in `ROADMAP.md`: no model, the same calls
through every tool, so it times the bridge and nothing else.

**Setup.** The calls a careful agent makes for each task, replayed through
each tool on the rig of {where} (the same SSH server, cores and stand-in
Virtuoso; loopback, and {far} ms of round trip added by `delay.py`). A task
is a list of waves: the calls in a wave do not depend on each other; each
wave depends on the answers before it. Each tool ran each task **one call at
a time**, and **merged by hand**: each wave rewritten into one SKILL
expression that returns a list of the answers, which any tool can carry.
Bifrost also ran each task **pipelined**: each wave's calls sent together
over its SKILL relay (`SkillRelay.call_many`), each still its own call with
its own token, checksum and status, vetted and journalled as `Ciw.run` does.
Bifrost used its default path (the SKILL relay over SSH, paramiko);
virtuoso-bridge-lite its tunnel and daemon; skillbridge its Unix socket
through `ssh -N -L`. {tasks['repeats']} runs of each, interleaved; every answer
checked byte for byte. Bifrost commit {commit}{' (with changes not yet committed)' if dirty else ''}; {env['date']}.{closed_setup}

{chr(10).join(plan)}

The answer sizes are assumptions. A write is timed as a call with a
one-character answer: the stand-in changes nothing, so the race times a
write's traffic, not its effect.

![Whole tasks over a network, through each tool and each way](figures/tasks_network.svg)

*Median time of each task over a {far} ms round trip, a bar per tool and
way (Bifrost blue, virtuoso-bridge-lite orange, skillbridge green); each
task on its own scale. Trips: round trips the task paid, measured as its
extra time at {far} ms over loopback, divided by {far} ms.{closed_caption} Against
a stand-in Virtuoso, not a real one.*

**Reading.** One call at a time over {far} ms, reviewing the cell took
Bifrost {_ms(b1)} ms, skillbridge {_ms(s1)} ms and virtuoso-bridge-lite
{_ms(v1)} ms ({x(v1, b1)} as long as Bifrost). Merged by hand, each tool waits
once per wave: Bifrost took {_ms(bm)} ms, skillbridge {_ms(sm)} ms and
virtuoso-bridge-lite {_ms(vm)} ms. Pipelined, Bifrost took
{_ms(bp)} ms to review and {_ms(bp2)} ms to resize ({_ms(bm2)} ms merged by
hand) without the calls being rewritten into one. Fifty independent calls
took Bifrost {_ms(f1)} ms one at a time, {_ms(fp)} ms pipelined and {_ms(fm)} ms
merged by hand; `ROADMAP.md` set under 60 ms pipelined as the mark for
pipelining: {met}. One at a time, virtuoso-bridge-lite paid about
{v_trips / v_calls:.1f} round trips a call, Bifrost about {b_trips / v_calls:.1f}.
{same} {fastest} Each at its best, Bifrost and skillbridge finished every
task within {_ms(bs_gap)} ms of each other, and virtuoso-bridge-lite took
{_x(min(v_ratio))} to {_x(max(v_ratio))} as long. Pipelined, Bifrost was
{_ms(min(p_gap))} to {_ms(max(p_gap))} ms behind the fastest run, without the
calls being rewritten into one. {wrong} of {runs} runs had an error.{closed_reading}

{task_race_table(tasks)}

**What this does not show.** There is no model here: an agent's turns,
seconds each, are not in these times, and the live mode of the race (the
same model driving each tool) is still to be built. There is no real
Virtuoso: its evaluation time would add the same to every tool. The calls
and their answer sizes are assumptions, and no write's effect is checked.
{_pipelined_how(tasks)} Merging by hand needs the agent to write the merged SKILL,
and the wave then succeeds or fails as one expression. Calling the other
tools from several threads at once was not tried.{closed_limits}"""


# ------------------------------------------------------------ the schematic mirror
#: Each way of reading the cell in the mirror's review, in the order the
#: table shows them; then the same review of one instance (get_instance).
MIRROR_LANES = (("Bifrost", "mirror"), ("Bifrost", "mirror, stamp not confirmed"),
                ("Bifrost", "mirror, every read checked"),
                ("Bifrost", "mirror, every read checked, stamp not confirmed"),
                ("Bifrost", "no mirror"), ("virtuoso-bridge-lite", "each read"),
                ("skillbridge", "each read"),
                ("Bifrost", "instance, mirror"), ("Bifrost", "instance, no mirror"),
                ("virtuoso-bridge-lite", "instance, each read"),
                ("skillbridge", "instance, each read"))
#: The lanes each panel of the figure shows. The stamp does not change the
#: stand-in's times (it answers at once), so the times are shown once, with
#: it confirmed; the middle panel counts what it changes, Virtuoso's reads.
MIRROR_TIMED = (("Bifrost", "mirror"), ("Bifrost", "mirror, every read checked"),
                ("Bifrost", "no mirror"), ("virtuoso-bridge-lite", "each read"),
                ("skillbridge", "each read"))
MIRROR_COUNTED = ("mirror", "mirror, stamp not confirmed", "mirror, every read checked",
                  "mirror, every read checked, stamp not confirmed", "no mirror")
MIRROR_INSTANCE = (("Bifrost", "instance, mirror"), ("Bifrost", "instance, no mirror"),
                   ("virtuoso-bridge-lite", "instance, each read"),
                   ("skillbridge", "instance, each read"))
MIRROR_WAYS = {"mirror": "mirror on",
               "mirror, stamp not confirmed": "mirror on, stamp not confirmed",
               "mirror, every read checked": "every read checked",
               "mirror, every read checked, stamp not confirmed":
                   "every read checked, stamp not confirmed",
               "no mirror": "mirror off", "each read": "keeps nothing",
               "instance, mirror": "mirror on", "instance, no mirror": "mirror off",
               "instance, each read": "keeps nothing"}
#: The middle panel's labels: every lane there is Bifrost's.
MIRROR_COUNT_LABELS = {"mirror": "mirror on, stamp confirmed",
                       "mirror, stamp not confirmed": "mirror on, stamp not confirmed",
                       "mirror, every read checked": "every read checked, stamp confirmed",
                       "mirror, every read checked, stamp not confirmed":
                           "every read checked, not confirmed",
                       "no mirror": "mirror off"}
#: How Bifrost answered a read, as the mirror reports it ("plain": the mirror off).
MIRROR_ANSWERS = (("copy", "mirror", "from the copy, no call"),
                  ("same", "mirror", "checked, unchanged: one line back"),
                  ("read", "mirror", "read whole: the first, or changed"),
                  ("plain", "no mirror", "mirror off: read whole"))


def _mirror_far(m: dict) -> int:
    return max(c["rtt_ms"] for c in m["conditions"])


def _mirror_row(m: dict, rtt: int, tool: str, way: str) -> dict | None:
    return next((r for r in m["rows"] if (r["rtt_ms"], r["tool"], r["way"]) == (rtt, tool, way)),
                None)


def _per_read(m: dict, rtt: int, answer: str, way: str) -> float | None:
    r = _mirror_row(m, rtt, "Bifrost", way)
    got = (r or {}).get("per_read_ms", {}).get(answer)
    return got["median"] if got else None


def _size(n: float) -> str:
    """Answer bytes for running text: kB below a megabyte, else MB."""
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{n / 1e3:.0f} kB" if n >= 1e4 else \
        f"{n / 1e3:.1f} kB"


def _ms_fine(x: float) -> str:
    """Milliseconds, with the digits a time well under one needs."""
    return f"{x:.3f}" if x < 0.1 else _ms(x)


def _in_virtuoso(r: dict) -> str:
    """How many times Virtuoso read the cell in a review (a range if the
    repeats differed)."""
    got = r.get("virtuoso_reads")
    return f"{got[0]} to {got[-1]}" if isinstance(got, list) else str(got)


def mirror_rows(m: dict) -> list[dict]:
    rows = []
    for c in m["conditions"]:
        for tool, way in MIRROR_LANES:
            r = _mirror_row(m, c["rtt_ms"], tool, way)
            if not r:
                continue
            a, by = r["answers"], r.get("checked_by", {})
            rows.append({"rtt_ms": r["rtt_ms"], "tool": tool, "way": way,
                         "reads_what": r.get("what", "cell"), "how": r["how"],
                         "reads": r["reads"], "from_copy": a.get("copy", 0),
                         "checked_unchanged": a.get("same", 0),
                         "checked_by_stamp": by.get("stamp", 0),
                         "checked_by_reading": by.get("read", 0),
                         "read_whole": a.get("read", 0) + a.get("plain", 0),
                         "reads_in_virtuoso": _in_virtuoso(r),
                         "calls": r["calls"], "answer_bytes": r["answer_bytes"],
                         "n": r["n"], "median_ms": r["median_ms"], "min_ms": r["min_ms"],
                         "max_ms": r["max_ms"], "errors": r["errors"]})
    return rows


def _mirror_bars(body: list[str], desc: list[str], m: dict, far: int, y: float,
                 lanes, prefix: str) -> float:
    """A panel of the review's times, a bar per tool and way; returns the y below it."""
    left, way_x, base, bar_max = 16, 168, 300, 200
    lanes = [lane for lane in lanes if _mirror_row(m, far, *lane)]
    top_v = max(_mirror_row(m, far, *lane)["median_ms"] for lane in lanes)
    body.append(f"<line x1='{base}' x2='{base}' y1='{y + 8}' y2='{y + 8 + 24 * len(lanes)}' "
                f"stroke='{HAIR}'/>")
    shown = None
    for j, (tool, way) in enumerate(lanes):
        cy = y + 20 + j * 24
        r = _mirror_row(m, far, tool, way)
        v = r["median_ms"]
        if tool != shown:
            body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{tool}</text>")
            shown = tool
        body.append(f"<text x='{way_x}' y='{cy + 4.5:.1f}' fill='{INK_2}'>"
                    f"{MIRROR_WAYS[way]}</text>")
        length = max(3.0, bar_max * v / top_v)
        extra = f", {r['calls']} calls, {_size(r['answer_bytes'])}"
        tip = f"{prefix}, {tool}, {MIRROR_WAYS[way]}: {_ms(v)} ms{extra}"
        body.append(f"<path d='{_rounded_bar(base, cy - 7, length)}' "
                    f"fill='{TOOL_COLOURS[tool]}'><title>{_esc(tip)}</title></path>")
        body.append(f"<text x='{base + length + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                    f"{_ms(v)} ms<tspan fill='{INK_2}'>{_esc(extra)}</tspan></text>")
        desc.append(tip)
    return y + 8 + 24 * len(lanes) + 34


def mirror_figure(m: dict, path: Path) -> None:
    """The review of one cell over the delayed link, a bar per way of
    reading; how many times Virtuoso itself read the cell; the same review
    of one instance."""
    far, s, cell, inst = _mirror_far(m), m["session"], m["cell"], m["instance"]
    reads = s["turns"] * s["reads_per_turn"]
    left = 16
    title = f"Reading one cell again and again, over a {far} ms round trip"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>A review of {s['turns']} turns, "
            f"{s['reads_per_turn']} reads of a {cell['bytes'] / 1e3:.0f} kB cell in each: "
            f"{reads} reads. Median of {m['repeats']} runs. Shorter is faster.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Against a stand-in Virtuoso, not a real "
            "one.</text>"]
    desc: list[str] = []
    y = 108
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>The whole review"
                f"<tspan font-weight='normal' fill='{INK_2}'>: the {reads} reads' time, added "
                "up</tspan></text>")
    y = _mirror_bars(body, desc, m, far, y, MIRROR_TIMED, "The whole review")

    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Reads of the cell "
                f"in Virtuoso<tspan font-weight='normal' fill='{INK_2}'>: in the review, "
                "as the stand-in counted them</tspan></text>")
    base, bar_max = 330, 200
    counted = [way for way in MIRROR_COUNTED if _mirror_row(m, far, "Bifrost", way)]
    body.append(f"<line x1='{base}' x2='{base}' y1='{y + 8}' y2='{y + 8 + 24 * len(counted)}' "
                f"stroke='{HAIR}'/>")
    for j, way in enumerate(counted):
        cy = y + 20 + j * 24
        r = _mirror_row(m, far, "Bifrost", way)
        got = r["virtuoso_reads"]
        v = max(got) if isinstance(got, list) else got
        label = MIRROR_COUNT_LABELS[way]
        body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK_2}'>{_esc(label)}</text>")
        length = max(3.0, bar_max * v / reads)
        tip = f"Reads of the cell in Virtuoso, Bifrost, {label}: {_in_virtuoso(r)} of {reads}"
        body.append(f"<path d='{_rounded_bar(base, cy - 7, length)}' "
                    f"fill='{TOOL_COLOURS['Bifrost']}'><title>{_esc(tip)}</title></path>")
        body.append(f"<text x='{base + length + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                    f"{_in_virtuoso(r)}<tspan fill='{INK_2}'> of {reads}</tspan></text>")
        desc.append(tip)
    y += 8 + 24 * len(counted) + 34

    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>One instance, "
                f"read the same way<tspan font-weight='normal' fill='{INK_2}'>: get_instance, "
                f"{inst['parameters']} parameters, {inst['bytes'] / 1e3:.1f} kB</tspan></text>")
    y = _mirror_bars(body, desc, m, far, y, MIRROR_INSTANCE, "One instance")
    _legend(body, left, y)
    notes = [(INK_2, "Calls: requests that reached Virtuoso. kB, MB: the answer text that came "
                     "back."),
             (INK_2, f"The gaps between reads are assumed: {s['reads_per_turn']} reads a turn, "
                     f"{s['read_gap_s']:g} s apart, turns {s['turn_gap_s']:g} s apart. The "
                     f"mirror trusts\na check for {s['trust_s']['mirror']:g} s; the change "
                     f"stamp may answer for {s['stamp_s']:g} s after a full comparison. The\n"
                     f"designer changes and saves the cell before turn {s['edit_before_turn']}."),
             (INK_2, "Mirror on: with the change stamp confirmed, as on a release whose "
                     "self-test passed.\nThe stand-in's stamp plays a cell never open with "
                     "unsaved changes."),
             (INK_2, "The stand-in answers at once: Virtuoso's own time to read the cell is "
                     "not in these\ntimes. The middle panel counts those reads instead; the "
                     "other two tools read it every time.")]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, "fig-mirror", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def mirror_table(m: dict) -> str:
    rtts = [c["rtt_ms"] for c in m["conditions"]]
    head = " | ".join("Loopback" if r == 0 else f"{r} ms round trip" for r in rtts)
    lines = [f"| Tool | Way | Reads: from the copy / checked, unchanged / read whole | "
             f"Checks: by the stamp / by reading | Reads in Virtuoso | Calls to Virtuoso | "
             f"Answer bytes | {head} | Reads with an error |",
             "|---|---|---|---|---|---|---|" + "---|" * len(rtts) + "---|"]
    for tool, way in MIRROR_LANES:
        rows = [_mirror_row(m, r, tool, way) for r in rtts]
        if not all(rows):
            continue
        a, by = rows[0]["answers"], rows[0].get("checked_by", {})
        whole = a.get("read", 0) + a.get("plain", 0)
        checks = f"{by.get('stamp', 0)} / {by.get('read', 0)}" if a.get("same") else "-"
        times = " | ".join(f"{_ms(r['median_ms'])} ms ({_ms(r['min_ms'])} to "
                           f"{_ms(r['max_ms'])})" for r in rows)
        errors = sum(r["errors"] for r in rows)
        reads = sum(r["reads"] * r["n"] for r in rows)
        what = "instance: " if rows[0].get("what") == "instance" else ""
        lines.append(f"| {tool} | {what}{MIRROR_WAYS[way]} | {a.get('copy', 0)} / "
                     f"{a.get('same', 0)} / {whole} | {checks} | {_in_virtuoso(rows[0])} | "
                     f"{rows[0]['calls']} | {rows[0]['answer_bytes']:,} | {times} | "
                     f"{errors} of {reads:,} |")
    per = ["| One read of the cell (Bifrost), answered | " + " | ".join(
               "Loopback" if r == 0 else f"{r} ms round trip" for r in rtts) + " |",
           "|---|" + "---|" * len(rtts)]
    for kind, way, label in MIRROR_ANSWERS:
        cells = [(_mirror_row(m, r, "Bifrost", way) or {}).get("per_read_ms", {}).get(kind)
                 for r in rtts]
        if not all(cells):
            continue
        per.append(f"| {label} | " + " | ".join(
            f"{_ms_fine(c['median'])} ms ({c['n']:,} reads)" for c in cells) + " |")
    return "\n".join(lines) + "\n\n" + "\n".join(per)


def mirror_section(m: dict, n: int, comp_n: int | None) -> str:
    far, s, cell, inst, env = (_mirror_far(m), m["session"], m["cell"], m["instance"],
                               m["environment"])
    commit = m["tools"]["Bifrost"]["commit"][:7]
    dirty = m["tools"]["Bifrost"].get("uncommitted_changes")
    reads = s["turns"] * s["reads_per_turn"]

    def row(tool: str, way: str, rtt: int = far) -> dict:
        return _mirror_row(m, rtt, tool, way)

    on, unconfirmed, checked, checked_unconfirmed, off = (
        row("Bifrost", w) for w in MIRROR_COUNTED)
    vbl, sb = row("virtuoso-bridge-lite", "each read"), row("skillbridge", "each read")
    i_on, i_off = row("Bifrost", "instance, mirror"), row("Bifrost", "instance, no mirror")
    i_vbl = row("virtuoso-bridge-lite", "instance, each read")
    i_sb = row("skillbridge", "instance, each read")
    on0, off0 = row("Bifrost", "mirror", 0), row("Bifrost", "no mirror", 0)
    a, by = on["answers"], on.get("checked_by", {})
    copy, same = _per_read(m, far, "copy", "mirror"), _per_read(m, far, "same", "mirror")
    whole, plain = _per_read(m, far, "read", "mirror"), _per_read(m, far, "plain", "no mirror")
    saved = 100 * (1 - on["median_ms"] / off["median_ms"])
    saved_checked = 100 * (1 - checked["median_ms"] / off["median_ms"])
    saved0 = 100 * (1 - on0["median_ms"] / off0["median_ms"])
    saved_inst = 100 * (1 - i_on["median_ms"] / i_off["median_ms"])
    wrong = sum(r["errors"] for r in m["rows"])
    total = sum(r["reads"] * r["n"] for r in m["rows"])
    pages = -(-cell["lines"] // 40)
    where = f"section {comp_n}" if comp_n else "the competitor benchmark"
    rigs = ("; each round trip on a fresh rig, every stand-in and helper started afresh, "
            "since virtuoso-bridge-lite's daemon refuses requests beyond 4,096 in 15 minutes "
            "(its nonce cache, `RB_NONCE_CACHE_MAX`, at its default), which two rounds of "
            "this compressed review would exceed; a real review sends it 90 in about 15 "
            "minutes" if m.get("rigs") else "")
    return f"""## {n}. The schematic mirror: one cell read again and again

**Question.** Every Bifrost tool that reasons about a circuit reads the cell
whole, and an agent reviewing a cell reads it many times. How much of that
does the schematic mirror (`docs/mirror.md`) save, how often must Virtuoso
still read the cell itself, and does a change the designer makes in
Virtuoso still show?

**Setup.** A scripted review of one cell: {s['turns']} turns, {s['reads_per_turn']}
reads of the cell in each, {s['read_gap_s']:g} s apart, and turns {s['turn_gap_s']:g} s
apart, longer than the mirror's {s['trust_s']['mirror']:g} s trust window, so each
turn's first read checks the copy against Virtuoso. Before turn
{s['edit_before_turn']} the designer changes the cell in Virtuoso and saves it,
not through Bifrost, so the mirror is not told. The gaps are assumptions: the
mirror's clock is stepped by them, not waited out, and only the reads are
timed. The cell is the stand-in's made-up `{cell['name'].split('/')[1]}`: 280
transistors, {cell['lines']} lines and {cell['bytes']:,} bytes as `ag_getSch` prints them,
the size the task race assumes for a cell's instances. Bifrost read it
through `Mirror.read`, which every tool that reads a circuit calls: **mirror
on** (its default trust window), with the change stamp confirmed, as on a
release whose `skill_selftest` stamp check passed, and **not confirmed** (the
default until then: every check reads the cell); **every read checked**
(`mirror.trust_s = 0`), the case where no two of the agent's reads fall
inside the window, both ways; and **mirror off**, `ag_getSch` every read, as
before the mirror; all over its default path, the SKILL relay over SSH
(paramiko). The stamp may answer a check for {s['stamp_s']:g} s after the copy was
last compared in full. The same review was run on one instance,
`{inst['name'].split(' ')[1]}`, with a made-up CDF of {inst['parameters']} parameters ({inst['bytes']:,} bytes as
`ag_getInst` prints it), through `Mirror.read_instance` (`get_instance`).
virtuoso-bridge-lite and skillbridge keep nothing, so each of their reads
brought the whole cell or instance (`benchBytes`, as the task race reads a
cell). The stand-in counted how many times it read the cell or instance,
outside the timed part; its change stamp is the cell's edit count, so it
plays a cell never open with unsaved changes whose files have settled by the
next check. The rig of {where}: loopback, and {far} ms of round trip added by
`delay.py`{rigs}. {m['repeats']} runs of each review, interleaved. Every answer was
checked outside the timed part: Bifrost's lines against the cell as the
stand-in held it after the edits so far, and how the mirror answered each
read, and how Virtuoso checked it, against the script; the other tools'
answers byte for byte. Bifrost commit
{commit}{' (with changes not yet committed)' if dirty else ''}; {env['date']}.

![Reading one cell again and again, through each tool](figures/mirror.svg)

*Top: median time of the whole review over a {far} ms round trip, a bar per
tool and way of reading (Bifrost blue, virtuoso-bridge-lite orange,
skillbridge green), with the calls that reached Virtuoso and the answer text
that came back. Middle: how many times Virtuoso itself read the cell in the
review, by Bifrost's way of reading. Bottom: the same review of one instance.
Against a stand-in Virtuoso, not a real one.*

**Reading.** Over {far} ms, the review's {reads} reads took Bifrost
{_ms(on['median_ms'])} ms with the mirror on and {_ms(off['median_ms'])} ms with it off,
{saved:.0f} % less: {on['calls']} calls to Virtuoso instead of {off['calls']}, and
{_size(on['answer_bytes'])} of answers instead of {_size(off['answer_bytes'])}. The
{a.get('copy', 0)} reads inside the trust window came from the copy, with no
call, in {_ms_fine(copy)} ms each. The first read of each other turn checked the
copy in one call whose answer was one line ({_ms(same)} ms, against
{_ms(plain)} ms for a read of the whole cell with the mirror off). Of those
{a.get('same', 0)} checks, the change stamp answered {by.get('stamp', 0)} without reading the
cell in Virtuoso; the other {by.get('read', 0)} read it, since the copy is compared in
full at least every {s['stamp_s']:g} s. So Virtuoso read the cell
{_in_virtuoso(on)} times in the review, against {_in_virtuoso(unconfirmed)} with the stamp not
confirmed and {_in_virtuoso(off)} with the mirror off. With every read checked, the
review took {_ms(checked['median_ms'])} ms, {saved_checked:.0f} % less than with the mirror
off: what is saved in time is then only the transfer, but the stamp cut
Virtuoso's reads from {_in_virtuoso(checked_unconfirmed)} to {_in_virtuoso(checked)}. The first read, and the
first after the designer's change, brought the cell whole ({_ms(whole)} ms):
the change showed at the first read after it, as the script required. On
loopback the mirror on saved {saved0:.0f} % ({_ms(on0['median_ms'])} against
{_ms(off0['median_ms'])} ms). Keeping nothing, skillbridge took {_ms(sb['median_ms'])} ms and
virtuoso-bridge-lite {_ms(vbl['median_ms'])} ms over {far} ms. The instance's review
took {_ms(i_on['median_ms'])} ms with the mirror and {_ms(i_off['median_ms'])} ms without it,
{saved_inst:.0f} % less ({i_on['calls']} calls instead of {i_off['calls']}; Virtuoso read it
{_in_virtuoso(i_on)} times instead of {_in_virtuoso(i_off)}); skillbridge took
{_ms(i_sb['median_ms'])} ms and virtuoso-bridge-lite {_ms(i_vbl['median_ms'])} ms. {wrong} of
{total:,} reads were wrong.

{mirror_table(m)}

**What this does not show.** The stand-in answers at once. In Virtuoso a
check that reads the cell takes as long as a read, so Virtuoso's own time to
read it adds to every read the middle panel counts; that time is not in
these numbers, and how long it is on a real design was not measured. The
stand-in's stamp is the best case: a cell never open with unsaved changes. A
cell the designer has open in Virtuoso and saved themselves is read at every
check, as with the stamp not confirmed (`docs/mirror.md`), and the stamp is
used only once `skill_selftest` has passed its stamp check on the release.
The gaps between reads are assumed: how many reads fall inside the trust
window decides the saving in time, between the rows "mirror on" and "every
read checked". A change the designer makes shows at the next check, up to
the trust window late; the script makes its change between turns, so that
delay is not in it. Over VNC a read is a typed call and a page read for
every 40 lines (this cell: {pages} pages) and a check is one page; the rig has no
CIW, so that case is not timed. The mirror has not run against a real
Virtuoso (`docs/manual-test-checklist.md`, section 7u)."""


# ----------------------------------------------------------- transactions
TX_LANES = (("Bifrost", "one call"), ("Bifrost", "a change at a time"),
            ("virtuoso-bridge-lite", "each edit"), ("virtuoso-bridge-lite", "merged by hand"),
            ("skillbridge", "each edit"), ("skillbridge", "merged by hand"))
TX_WAYS = {"one call": "one call", "a change at a time": "a change at a time",
           "each edit": "a call per edit", "merged by hand": "merged by hand"}
#: The plan size the ROADMAP's target names, shown in the figure's first panel.
TX_TARGET = 50


def _tx_far(t: dict) -> int:
    return max(c["rtt_ms"] for c in t["conditions"])


def _tx_row(t: dict, rtt: int, n: int, tool: str, way: str) -> dict | None:
    return next((r for r in t["rows"]
                 if (r["rtt_ms"], r["changes"], r["tool"], r["way"]) == (rtt, n, tool, way)),
                None)


def _trips(c: dict) -> str:
    """Round trips, with the calls when they differ."""
    trips = f"{c['trips']} round trip{'s' * (c['trips'] != 1)}"
    return trips if c["calls"] == c["trips"] else f"{trips} ({c['calls']} calls)"


def _saves(c: dict) -> str:
    got = c.get("saves")
    return "" if got is None else f", {got} save{'s' * (got != 1)}"


def transactions_rows(t: dict) -> list[dict]:
    rows = []
    for r in t["rows"]:
        c, v = r["commit"], r["revert"]
        rows.append({"rtt_ms": r["rtt_ms"], "changes": r["changes"], "tool": r["tool"],
                     "way": r["way"], "how": r["how"], "n": r["n"],
                     "begin_ms": r["begin_ms"]["median"], "stage_ms": r["stage_ms"]["median"],
                     "commit_ms": r["commit_ms"]["median"], "commit_min_ms": r["commit_ms"]["min"],
                     "commit_max_ms": r["commit_ms"]["max"],
                     "revert_ms": r["revert_ms"]["median"],
                     "begin_to_commit_ms": r["median_ms"],
                     "commit_calls": c["calls"], "commit_round_trips": c["trips"],
                     "commit_saves": c.get("saves", ""),
                     "commit_request_bytes": c["request_bytes"],
                     "commit_answer_bytes": c["answer_bytes"],
                     "revert_calls": v["calls"], "revert_round_trips": v["trips"],
                     "revert_saves": v.get("saves", ""), "errors": r["errors"]})
    return rows


def _tx_bars(body: list[str], desc: list[str], bars: list[tuple], y: float,
             prefix: str, fmt=None) -> float:
    """A panel of bars: (first label, second label, colour, value, extra) each,
    the first label shown once for a run of equal ones; returns the y below.
    The value is shown by ``fmt`` (milliseconds unless given)."""
    fmt = fmt or (lambda v: f"{_ms(v)} ms")
    left, way_x, base, bar_max = 16, 168, 300, 200
    top_v = max(b[3] for b in bars)
    body.append(f"<line x1='{base}' x2='{base}' y1='{y + 8}' y2='{y + 8 + 24 * len(bars)}' "
                f"stroke='{HAIR}'/>")
    shown = None
    for j, (first, second, colour, v, extra) in enumerate(bars):
        cy = y + 20 + j * 24
        if first != shown:
            body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{_esc(first)}</text>")
            shown = first
        body.append(f"<text x='{way_x}' y='{cy + 4.5:.1f}' fill='{INK_2}'>{_esc(second)}</text>")
        length = max(3.0, bar_max * v / top_v)
        tip = f"{prefix}, {first}, {second}: {fmt(v)}{extra}"
        body.append(f"<path d='{_rounded_bar(base, cy - 7, length)}' "
                    f"fill='{colour}'><title>{_esc(tip)}</title></path>")
        body.append(f"<text x='{base + length + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                    f"{_esc(fmt(v))}<tspan fill='{INK_2}'>{_esc(extra)}</tspan></text>")
        desc.append(tip)
    return y + 8 + 24 * len(bars) + 34


def transactions_figure(t: dict, path: Path) -> None:
    """The commit of the target plan over the delayed link, a bar per tool
    and way; Bifrost's commit by plan size, one call against a change at a
    time."""
    far, cell, left = _tx_far(t), t["cell"], 16
    sizes = t["changes"]["sizes"]
    title = f"Committing {TX_TARGET} changes, over a {far} ms round trip"
    repeats = {int(k): v for k, v in t["repeats"].items()}
    runs = f"Median of {repeats[TX_TARGET]} runs" + "".join(
        f", {v} for {k} changes" for k, v in sorted(repeats.items()) if v != repeats[TX_TARGET])
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>One transaction on a "
            f"{cell['bytes'] / 1e3:.0f} kB cell of 280 transistors. {runs}.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Shorter is faster. Against a stand-in "
            "Virtuoso, not a real one.</text>"]
    desc: list[str] = []
    y = 108
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>{TX_TARGET} changes"
                f"<tspan font-weight='normal' fill='{INK_2}'>: the commit, from the call to "
                "its answer</tspan></text>")
    bars = []
    for tool, way in TX_LANES:
        r = _tx_row(t, far, TX_TARGET, tool, way)
        if r:
            bars.append((tool, TX_WAYS[way], TOOL_COLOURS[tool], r["commit_ms"]["median"],
                         f", {_trips(r['commit'])}{_saves(r['commit'])}"))
    y = _tx_bars(body, desc, bars, y, f"{TX_TARGET} changes")
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Bifrost's commit, "
                f"by plan size<tspan font-weight='normal' fill='{INK_2}'>: one call against a "
                "change at a time</tspan></text>")
    bars = []
    for n in sizes:
        for way in ("one call", "a change at a time"):
            r = _tx_row(t, far, n, "Bifrost", way)
            if r:
                bars.append((f"{n} changes", TX_WAYS[way], TOOL_COLOURS["Bifrost"],
                             r["commit_ms"]["median"], f", {_trips(r['commit'])}"))
    y = _tx_bars(body, desc, bars, y, "Bifrost's commit")
    _legend(body, left, y)
    notes = [(INK_2, "Round trips: the times the laptop waited for Virtuoso. A plan over 1,200 "
                     "characters goes in parts,\nall sent together: one round trip. Saves: "
                     "the stand-in counted them."),
             (INK_2, "Merged by hand: one SKILL program the agent writes itself. Nothing in "
                     "it refuses a value\nsomeone changed, puts values back or runs the CDF "
                     "callbacks, unless the agent wrote that too."),
             (INK_2, "The stand-in answers at once and has no CDF callbacks: Virtuoso's own "
                     "time to set each\nvalue, run its callback and save the cell is not in "
                     "these times.")]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, "fig-transactions", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def transactions_table(t: dict) -> str:
    rtts = list(dict.fromkeys(c["rtt_ms"] for c in t["conditions"]))
    head = " | ".join(f"Commit, {'loopback' if r == 0 else f'{r} ms'}" for r in rtts)
    rhead = " | ".join(f"Revert, {'loopback' if r == 0 else f'{r} ms'}" for r in rtts)
    lines = [f"| Changes | Tool | Way | Commit: round trips (calls) | Saves in Virtuoso | "
             f"Request / answer bytes | {head} | {rhead} | Runs with an error |",
             "|---|---|---|---|---|---|" + "---|" * (2 * len(rtts)) + "---|"]
    for n in t["changes"]["sizes"]:
        for tool, way in TX_LANES:
            rows = [_tx_row(t, r, n, tool, way) for r in rtts]
            if not all(rows):
                continue
            c = rows[0]["commit"]
            saves = c.get("saves")
            times = " | ".join(f"{_ms(r['commit_ms']['median'])} ms" for r in rows)
            reverts = " | ".join(f"{_ms(r['revert_ms']['median'])} ms" for r in rows)
            errors = sum(r["errors"] for r in rows)
            lines.append(f"| {n} | {tool} | {TX_WAYS[way]} | {c['trips']} ({c['calls']}) | "
                         f"{saves if saves is not None else 'not counted'} | "
                         f"{c['request_bytes']:,} / {c['answer_bytes']:,} | {times} | "
                         f"{reverts} | {errors} of {sum(r['n'] for r in rows)} |")
    return "\n".join(lines)


def transactions_section(t: dict, n: int, comp_n: int | None) -> str:
    far, cell, env = _tx_far(t), t["cell"], t["environment"]
    commit = t["tools"]["Bifrost"]["commit"][:7]
    dirty = t["tools"]["Bifrost"].get("uncommitted_changes")
    sizes = t["changes"]["sizes"]
    repeats = {int(k): v for k, v in t["repeats"].items()}

    def row(tool: str, way: str, size: int = TX_TARGET, rtt: int = far) -> dict:
        return _tx_row(t, rtt, size, tool, way)

    def ms(r: dict, what: str = "commit_ms") -> str:
        return _ms(r[what]["median"])

    one, each = row("Bifrost", "one call"), row("Bifrost", "a change at a time")
    vbl_e, vbl_m = row("virtuoso-bridge-lite", "each edit"), row("virtuoso-bridge-lite",
                                                                  "merged by hand")
    sb_e, sb_m = row("skillbridge", "each edit"), row("skillbridge", "merged by hand")
    one0, each0 = row("Bifrost", "one call", rtt=0), row("Bifrost", "a change at a time", rtt=0)
    big, small = max(sizes), min(sizes)
    one_big, each_big = row("Bifrost", "one call", big), row("Bifrost", "a change at a time", big)
    one_small = row("Bifrost", "one call", small)
    each_small = row("Bifrost", "a change at a time", small)
    ratio = each["commit_ms"]["median"] / one["commit_ms"]["median"]
    ratio0 = each0["commit_ms"]["median"] / one0["commit_ms"]["median"]
    ratio_big = each_big["commit_ms"]["median"] / one_big["commit_ms"]["median"]
    wrong = sum(r["errors"] for r in t["rows"])
    runs = sum(r["n"] for r in t["rows"])
    where = f"section {comp_n}" if comp_n else "the competitor benchmark"
    counts = ", ".join(f"{repeats[k]} for {k} changes" for k in sizes)
    quicker = [r for r in (vbl_m, sb_m) if r["commit_ms"]["median"] < one["commit_ms"]["median"]]
    faster = "".join(
        f" {r['tool']}'s one call was faster than Bifrost's ({ms(r)} ms against {ms(one)}): "
        "its request was a short call and its answer the values alone, where Bifrost's "
        "carried the plan and a checksum, its answer a row per value, and the laptop "
        "checked every value again." for r in quicker)
    return f"""## {n}. One-trip transactions: many edits in one round trip

**Question.** An agent that changes a circuit's values waits for every change
to land and be checked. How long does a transaction take to commit through
Bifrost in one call (agent.il 1.5.0, `docs/transactions.md`), against a
change at a time as before it, and against the same edits through
virtuoso-bridge-lite and skillbridge? How many round trips does each take,
and how many times does Virtuoso save the cell?

**Setup.** One transaction on the stand-in's made-up cell
`{cell['name'].split('/')[1]}` in `{cell['name'].split('/')[0]}`, the library Bifrost may write to (280
transistors, {cell['lines']} lines and {cell['bytes']:,} bytes as `ag_getSch` prints them).
Change k sets `w` (4u to 4.8u) or `nf` (2 to 4), in turn, on instance
M(k // 2 + 1); {', '.join(map(str, sizes[:-1]))} and {sizes[-1]} changes: {small} is the task race's resize (w and
nf on both halves of a pair), {TX_TARGET} the ROADMAP's target, {big} a plan long
enough to go in parts. Bifrost ran `DesignTransaction` as the `tx_*` tools
drive it, its snapshot read through the schematic mirror with the change
stamp confirmed, after the agent had read the cell (not timed):
`tx_begin`, the stages, `tx_commit(confirm=true)` and then
`tx_revert(confirm=true)`, each timed. **One call**
(`transactions.one_trip`, the default): the plan as `ag_txCommit`, after
`ag_txPlan` for each earlier part of a plan over 1,200 characters, all sent
together over the relay. **A change at a time**
(`transactions.one_trip = false`, and every commit before agent.il 1.5.0):
`ag_setParam`, which saves the cell, and a re-read of the instance for each
change, then `ag_checkAndSave`. virtuoso-bridge-lite and skillbridge have no
transactions, so they were timed the two ways an agent can make the same
edits through them, as the task race times a write: **a call per edit**,
one call to write each value (answer `t`), one to read it back
({t['readback_bytes']} bytes) and one to save; and **merged by hand**, one SKILL program
the agent writes itself that sets every value, reads each back and saves
(answer: {t['readback_bytes']} bytes a value). The stand-in changes nothing for them, so
their writes are timed as traffic, and their requests are short `benchBytes`
calls rather than the program an agent would send; Bifrost's plan is sent in
full. The stand-in counted its saves, outside the timed part. Every run was
checked outside the timed part: Bifrost's answers (committed by the path
asked for, every change applied, then reverted clean) and the cell as the
stand-in held it after the commit and after the revert; the other tools'
answers byte for byte. The rig of {where}: loopback, and {far} ms of round
trip added by `delay.py`; a fresh rig for each plan size, since
virtuoso-bridge-lite's daemon refuses requests beyond 4,096 in 15 minutes
(its nonce cache, `RB_NONCE_CACHE_MAX`, at its default), and runs of each
way interleaved, as many as that allows: {counts}. Bifrost commit
{commit}{' (with changes not yet committed)' if dirty else ''}; {env['date']}.

![Committing {TX_TARGET} changes, through each tool](figures/transactions.svg)

*Top: median time of the commit of {TX_TARGET} changes over a {far} ms round trip, a
bar per tool and way (Bifrost blue, virtuoso-bridge-lite orange, skillbridge
green), with the round trips and, for Bifrost, the saves the stand-in
counted. Bottom: Bifrost's commit by plan size, in one call and a change at
a time. Against a stand-in Virtuoso, not a real one.*

**Reading.** Over {far} ms, Bifrost committed {TX_TARGET} changes in one call in
{ms(one)} ms: {_trips(one['commit'])}, {one['commit']['saves']} save, a {one['commit']['request_bytes']:,}-byte plan and a
{one['commit']['answer_bytes']:,}-byte answer. A change at a time took {ms(each)} ms:
{_trips(each['commit'])} and {each['commit']['saves']} saves; one call was {ratio:.0f} times faster.
`tx_begin`, the mirror's check that the cell was as the agent had read it,
took {ms(one, 'begin_ms')} ms more, the same either way. A call per edit took {ms(vbl_e)} ms
through virtuoso-bridge-lite and {ms(sb_e)} ms through skillbridge
({_trips(sb_e['commit'])} each); merged by hand into one call, {ms(vbl_m)} ms and
{ms(sb_m)} ms. One round trip is open to any tool whose agent writes the SKILL
itself; what Bifrost's one call adds is the checks, built in and tested: a
value someone changed since `tx_begin` is refused, every value is read back
once all callbacks have run, the cell is saved once, and every value is put
back if one did not take.{faster} The revert went the same way ({ms(one, 'revert_ms')} ms in one
call, {ms(each, 'revert_ms')} ms a change at a time). {big} changes went as
{_trips(one_big['commit'])}, {ms(one_big)} ms against {ms(each_big)} ms a change at a
time ({ratio_big:.0f} times); the race's resize, {small} changes, {ms(one_small)} ms against
{ms(each_small)} ms. On loopback, {TX_TARGET} changes took {ms(one0)} ms in one call and
{ms(each0)} ms a change at a time ({ratio0:.0f} times). {wrong} of {runs:,} runs were wrong.

{transactions_table(t)}

**What this does not show.** The stand-in answers at once and its made-up
CDF has no callbacks, so Virtuoso's own time to set each value, run its
callback and save the cell is not in these times: a change at a time saved
the cell {each['commit']['saves']} times where one call saved it once, and how long a save takes
on a real design was not measured. The ROADMAP's target, {TX_TARGET} edits in one
round trip, is met on the stand-in; a change at a time took
{each['commit']['trips']} round trips, not the {TX_TARGET} the ROADMAP counted, since each
change is written and then read back. The other tools' times are their traffic for the same number of
calls, not the effect of an agent's SKILL. The task race's own resize task
was not run again with transactions. Over VNC a commit is one typed call and
its answer's pages; the rig has no CIW, so that case is not timed. Nothing
here has run against a real Virtuoso (`docs/manual-test-checklist.md`,
section 7v)."""


# ---------------------------------------------------------------- missions
#: The SKY130 circuits' names in the missions section.
MISSION_CIRCUITS = {"ota_5t": "5T OTA", "two_stage": "two-stage OTA"}


def _timed(d: dict) -> bool:
    """Whether a missions run had the timed look schedule (2db70b5 on)."""
    return "poll_early" in d["config"]


def _schedules(m: dict, before: dict | None) -> list[tuple[str, dict]]:
    """The runs to show, old schedule first, each named by what it ran."""
    runs = [d for d in (before, m) if d]
    return [("timed schedule" if _timed(d) else "old schedule", d)
            for d in sorted(runs, key=_timed)]


def _failing(headline: str | None) -> str:
    """'8 of 15' from summarise_corners' headline, or the headline itself."""
    got = re.match(r"(\d+ of \d+) corners fail", headline or "")
    return got.group(1) if got else (headline or "not run")


def _failing_count(headline: str | None) -> int | None:
    got = re.match(r"(\d+) of \d+ corners fail", headline or "")
    return int(got.group(1)) if got else None


def _s(x: float) -> str:
    return f"{x:.1f} s" if x >= 1 else f"{x:.2f} s"


def missions_rows(m: dict, before: dict | None) -> list[dict]:
    rows = []
    for name, d in _schedules(m, before):
        for r in d["seeds"]:
            h, x = r["by_hand"], r["mission"]
            rows.append({"schedule": name, "commit": d["environment"]["commit"],
                         "seed": r["seed"], "rounds": h["rounds"],
                         "simulations": h["simulations"], "same_points": r["same_points"],
                         "same_proposal": r["same_proposal"],
                         "by_hand_s": h["seconds_wall"],
                         "by_hand_simulation_s": h["seconds_simulation"],
                         "by_hand_corners_s": h["seconds_corners"],
                         "mission_s": x["seconds_wall"],
                         "mission_simulation_s": x["seconds_simulation"],
                         "mission_corners_s": x["seconds_corners"],
                         "mission_waiting_s": x["seconds_waiting_to_be_read"],
                         "mission_looks": x["polls"], "looks_per_round": x["polls_per_round"],
                         "meets_spec": x["meets_spec"] and h["meets_spec"],
                         "corners_pass": x["corners_pass"],
                         "corners": x["corners_headline"], "mission_state": x["state"],
                         "mission_outcome": x["outcome"],
                         "by_hand_tool_calls": h["tool_calls"],
                         "by_hand_tool_calls_least": h["tool_calls_least"],
                         "mission_tool_calls": x["tool_calls"]})
    return rows


def _med_of(d: dict, way: str, key: str) -> float:
    return st.median(r[way][key] for r in d["seeds"])


def missions_figure(m: dict, before: dict | None, path: Path) -> None:
    """Time to a checked proposal by hand and as a mission, per schedule;
    then the tool calls an agent makes for the job."""
    left, blue = 16, TOOL_COLOURS["Bifrost"]
    cfg, env = m["config"], m["environment"]
    seeds = len(m["seeds"])
    circuit = MISSION_CIRCUITS.get(cfg["circuit"], cfg["circuit"])
    title = f"Sizing the {circuit} with Bifrost: stepped by hand and as a mission"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>SKY130 with ngspice on "
            f"{env['cores_used']} cores: Bayesian optimisation, then "
            f"{len(cfg['corners']) * len(cfg['temps'])} corners. Median of {seeds} seeds.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Shorter is faster. The simulator is called "
            "directly, not through Virtuoso.</text>"]
    desc: list[str] = []
    y = 108
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Time to a checked "
                f"proposal<tspan font-weight='normal' fill='{INK_2}'>: from the first round to "
                "the corners' answer</tspan></text>")
    bars = []
    for name, d in _schedules(m, before):
        label = name[0].upper() + name[1:]
        bars.append((label, "stepped by hand", blue, _med_of(d, "by_hand", "seconds_wall"), ""))
        wait = _med_of(d, "mission", "seconds_waiting_to_be_read")
        bars.append((label, "as a mission", blue, _med_of(d, "mission", "seconds_wall"),
                     f", {_s(wait)} waiting"))
    y = _tx_bars(body, desc, bars, y, "Time to a checked proposal", _s)
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Tool calls the "
                f"agent makes<tspan font-weight='normal' fill='{INK_2}'>: for the same job"
                "</tspan></text>")
    bars = [("Stepped by hand", "reading each log", blue,
             _med_of(m, "by_hand", "tool_calls"), ""),
            ("Stepped by hand", "reading no log", blue,
             _med_of(m, "by_hand", "tool_calls_least"), ""),
            ("As a mission", "start, then status", blue,
             _med_of(m, "mission", "tool_calls"), "")]
    y = _tx_bars(body, desc, bars, y, "Tool calls",
                 lambda v: f"{v:.0f} call{'s' * (round(v) != 1)}")
    old = next((d for _, d in _schedules(m, before) if not _timed(d)), None)
    notes = [(INK_2, f"Old schedule: the first look at a round {old['config']['poll_first_s']:g} "
                     f"s after it started, then gaps growing {old['config']['poll_growth']:g} "
                     "times.")] if old else []
    notes += [(INK_2, "Timed schedule: the first look when the round should end, from the "
                      "rounds timed so far."),
              (INK_2, "Waiting: from a round's last simulation ending to the mission reading "
                      "it.\nHere a look only asks whether ngspice has finished; on Virtuoso "
                      "it reads the round's log."),
              (INK_2, "No model is in the loop: an agent's calls are counted, not timed.\nA "
                      "status call waits at most 10 minutes, so a longer mission takes one "
                      "more per 10 minutes.")]
    y = _notes(body, left, y + 4, notes)
    out = _svg(FIG_W, y - 8, "fig-missions", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def missions_table(m: dict, before: dict | None) -> str:
    lines = ["| Seed | Schedule | Rounds | Simulations | Same points and proposal | "
             "Stepped by hand | As a mission | Waiting to be read | Looks per round | "
             "Corners failing the spec |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for name, d in _schedules(m, before):
        for r in d["seeds"]:
            h, x = r["by_hand"], r["mission"]
            same = "yes" if r["same_points"] and r["same_proposal"] else "**no**"
            lines.append(f"| {r['seed']} | {name} | {h['rounds']} | {h['simulations']} | "
                         f"{same} | {_s(h['seconds_wall'])} | {_s(x['seconds_wall'])} | "
                         f"{_s(x['seconds_waiting_to_be_read'])} | {x['polls_per_round']:g} | "
                         f"{_failing(x['corners_headline'])} |")
    return "\n".join(lines)


def missions_section(m: dict, before: dict | None, n: int,
                     race_n: int | None = None) -> str:
    cfg, env, ck = m["config"], m["environment"], m["checkpoint"]
    runs = _schedules(m, before)
    seeds = len(m["seeds"])
    corners = len(cfg["corners"]) * len(cfg["temps"])
    temps = ", ".join(f"{t:g}" for t in cfg["temps"][:-1]) + f" and {cfg['temps'][-1]:g}"
    procs = ", ".join(cfg["corners"][:-1]) + f" and {cfg['corners'][-1]}"
    circuit = MISSION_CIRCUITS.get(cfg["circuit"], cfg["circuit"])
    old = next((d for _, d in runs if not _timed(d)), None)
    timed = next(d for _, d in runs if _timed(d))
    tcfg = timed["config"]
    every = [r for _, d in runs for r in d["seeds"]]
    same = all(r["same_points"] and r["same_proposal"] for r in every)
    met = all(r["by_hand"]["meets_spec"] and r["mission"]["meets_spec"] for r in every)
    sims = sorted({r["by_hand"]["simulations"] for r in every})
    fails = sorted({_failing_count(r["mission"]["corners_headline"]) for r in every},
                   key=lambda k: -1 if k is None else k)
    ended = sorted({(r["mission"]["state"], r["mission"]["outcome"]) for r in every})
    hand = _med_of(timed, "by_hand", "seconds_wall")
    miss = _med_of(timed, "mission", "seconds_wall")
    wait = _med_of(timed, "mission", "seconds_waiting_to_be_read")
    looks = _med_of(timed, "mission", "polls_per_round")
    simulating = _med_of(timed, "by_hand", "seconds_simulation")
    rounds = _med_of(timed, "by_hand", "rounds")
    def per_round(d: dict) -> float:
        return st.median(r["by_hand"]["seconds_simulation"] / r["by_hand"]["rounds"]
                         for r in d["seeds"])
    calls = _med_of(timed, "by_hand", "tool_calls")
    least = _med_of(timed, "by_hand", "tool_calls_least")
    mcalls = _med_of(timed, "mission", "tool_calls")
    stops = ck["stops"]
    gain = max(s["best_gain_db"] for s in stops)
    need = ck["spec"]["dc_gain_db"]["min"]
    if old:
        ocfg = old["config"]
        o_hand = _med_of(old, "by_hand", "seconds_wall")
        o_miss = _med_of(old, "mission", "seconds_wall")
        o_wait = _med_of(old, "mission", "seconds_waiting_to_be_read")
        old_setup = (f"the **old schedule** (Bifrost at commit {old['environment']['commit']}), the first look at "
                     f"a round {ocfg['poll_first_s']:g} s after it started, then gaps growing "
                     f"{ocfg['poll_growth']:g} times; and ")
        old_reading = (f"Under the old schedule a mission took {_s(o_miss)} against "
                       f"{_s(o_hand)} stepped by hand (medians of {seeds} seeds), and "
                       f"{_s(o_wait)} of it was waiting: a round's {cfg['batch']} simulations took "
                       f"about {_s(per_round(old))}, and the mission first looked "
                       f"{ocfg['poll_first_s']:g} s after the round started. Under the timed "
                       "schedule it took ")
        first_look = f"at {ocfg['poll_first_s']:g} s"
    else:
        old_setup, old_reading = "", "A mission took "
        first_look = "a second late"
    sims_text = f"{sims[0]}" if len(sims) == 1 else f"{sims[0]} to {sims[-1]}"
    if None in fails:
        fail_text = "some"
    elif len(fails) == 1:
        fail_text = f"{fails[0]}"
    else:
        fail_text = (" or ".join(map(str, fails)) if len(fails) == 2
                     else f"{fails[0]} to {fails[-1]}")
    timed_on = (f"; section {race_n} times the looks over SSH, through the stand-in"
                if race_n else "; that was not timed on a channel")
    ended_text = ("ended with its `corners` question, not a proposal"
                  if ended == [("done", "question")]
                  else "ended " + ", ".join(f"{a} ({b})" for a, b in ended))
    return f"""## {n}. Missions: a sizing job handed over in one call

**Question.** An agent that sizes a circuit with `bo_start` and `bo_step`
makes three tool calls a round, and each is a turn of its model. A mission
(`mission_start`, `docs/missions.md`, the ROADMAP's layer 3) hands the spec,
the knobs and the budget to the server once, and the server runs the rounds.
Does it choose the same designs as the rounds stepped by hand, how much longer
does it take, how many tool calls does it save, and does it stop to ask when
it should?

**Setup.** The SKY130 {circuit} of section 1 (its spec, least power), sized by
Bayesian optimisation from the designer's start with a budget of
{cfg['budget']} simulations in rounds of {cfg['batch']}, for seeds 0 to {seeds - 1}; then the
proposal at {corners} corners: {procs} at {temps} °C. Each seed went both ways,
with the same engine (`bayesopt.BayesOpt`, as the `bo_*` tools and a mission
make it) and ngspice called by the harness, {env['cores_used']} simulations at a time, one
per core. **Stepped by hand**: the rounds driven as an agent drives `bo_start`
and `bo_step`, then the corners as one more run. **As a mission**:
`mission.Mission`, the class the mission tools run, on a thread of its own,
with a runner that runs each round's simulations on a thread while the
mission looks at the round on its own schedule, as it reads a round's OCEAN
log on Virtuoso; then the same corners. Two look schedules, each run for every
seed: {old_setup}the **timed schedule** (Bifrost at commit {timed['environment']['commit']}), which times the rounds
it has run and first looks at one when it should end ({tcfg['poll_early']:g} of the expected
time), then every {tcfg['poll_gap']:g} of it, growing {tcfg['poll_growth']:g} times. Tool calls are counted as an
agent would make them: by hand, `bo_start`, then each round `run_ocean`,
`check_sim_log` and `bo_step`, then `pvt_script`, `run_ocean`,
`check_sim_log` and `summarise_corners`; as a mission, `mission_start` and
one `mission_status` that waits. No model is in the loop, so its turns are
counted, not timed. {env['when'][:10]}.

![Sizing the {circuit}, stepped by hand and as a mission](figures/missions.svg)

*Top: median time from the first round to the corners' answer over {seeds} seeds,
stepped by hand and as a mission, under each look schedule, with the time the
mission's rounds waited to be read. Bottom: the tool calls an agent makes for
the same job. ngspice called directly, not through Virtuoso.*

**Reading.** {'Both ways chose the same' if same else '**The two ways did not always choose the same**'} points in the same order in every
seed and run ({sims_text} simulations), and so the same proposal;
{'every proposal met the spec' if met else '**not every proposal met the spec**'} at the typical corner and 27 °C. {old_reading}{_s(miss)} against {_s(hand)}, {_s(wait)} of it waiting, with {looks:g} looks
a round. Of the {_s(hand)} stepped by hand, {_s(simulating)} was simulation ({rounds:g}
rounds) and most of the rest the optimiser's own work, fitting its model and
choosing each round, the same both ways. An agent stepping the job by hand
makes {calls:g} tool calls ({least:g} if it never reads a log); a mission takes
{mcalls:g}. A `mission_status` waits at most ten minutes, so a longer mission takes
one more call per ten minutes. Every proposal missed the spec at {fail_text} of
the {corners} corners, as a design of least power sized at one corner does,
and every mission {ended_text}.

{missions_table(m, before)}

**Stopping to ask.** With the gain spec raised to at least {need:g} dB, far
above any design the mission found (the best: {gain:.1f} dB), and a budget of
{ck['budget']} simulations, the mission stopped at its {stops[0]['why']} checkpoint after
{stops[0]['simulations']} simulations ({stops[0]['rounds']} rounds), went on with {ck['budget']} more when told
to and stopped at the checkpoint again after {stops[1]['simulations']}, and ended
`{ck['ended']}` when told to, with nothing proposed: {ck['tool_calls']} tool calls
({ck['tool_calls_note']}).

**What this does not show.** The harness calls ngspice itself, so a look at
a round only asks whether its thread has finished; on Virtuoso a round is an
OCEAN script and each look reads its log over a channel, which takes time.
The timed schedule waits at least {tcfg['poll_cost_share']:g} times as long as its last look
took, so looking takes at most a fifth of the channel's time (a unit test
checks it){timed_on}. A round here simulates in about
{_s(per_round(timed))}; with Spectre and a real PDK a round takes minutes, where a first look
{first_look} would cost little, and neither schedule was timed on such rounds.
The agent's turns are not timed: each call saved is a turn of its model,
which takes seconds, but no model ran. One circuit and one optimiser (the
pattern search runs as a mission the same way), on one machine: no licence
queue and no farm. Nothing here has run against a real Virtuoso:
`ag_runOcean`, which starts a mission's rounds there, has run only against
the stand-in."""


# ------------------------------------------------------------- design race
#: The sizing race's lanes, in the order the figure and the table show them.
DR_LANES = ("bifrost_mission", "bifrost_hand", "vbl", "skillbridge")
#: A round's four steps on the channel, as design_race.py records them.
DR_STEPS = ("write", "start", "read_log", "read_table")


def _dr_far(d: dict) -> int:
    return max(c["rtt_ms"] for c in d["conditions"])


def _dr_rows(d: dict, rtt: int, lane: str) -> list[dict]:
    return [r for r in d["rows"] if (r["rtt_ms"], r["lane"]) == (rtt, lane)]


def _dr_sum(d: dict, rtt: int, lane: str) -> dict | None:
    return next((s for s in d["summary"] if (s["rtt_ms"], s["lane"]) == (rtt, lane)), None)


def _dr_name(d: dict, lane: str) -> tuple[str, str]:
    return d["lanes"][lane]["tool"], d["lanes"][lane]["way"]


def _dr_channel(r: dict) -> float:
    return sum(v["s"] for v in (r.get("ops") or {}).values())


def _dr_steps(r: dict) -> int:
    return sum(v["n"] for v in (r.get("ops") or {}).values())


def _dr_per_round(d: dict, rtt: int, lane: str, f) -> float | None:
    """``f`` summed over every seed, per round: the seeds' rounds differ, the
    lanes' do not."""
    rows = [r for r in _dr_rows(d, rtt, lane) if r["wall_s"] is not None]
    rounds = sum(r["rounds"] for r in rows)
    return sum(f(r) for r in rows) / rounds if rounds else None


def _dr_power(r: dict) -> float | None:
    """The proposal's power as the loop measured it, from the row: the
    harness's summary rounds it to four decimal places of a watt."""
    return ((r.get("best") or {}).get("metrics") or {}).get("power_w")


def _dr_med(d: dict, rtt: int, lane: str, f) -> float | None:
    vals = [f(r) for r in _dr_rows(d, rtt, lane) if r["wall_s"] is not None]
    vals = [v for v in vals if v is not None]
    return st.median(vals) if vals else None


def design_race_rows(d: dict) -> list[dict]:
    out = []
    for r in d["rows"]:
        tool, way = _dr_name(d, r["lane"])
        ops, c = r.get("ops") or {}, r.get("check") or {}
        steps = {}
        for k in DR_STEPS:
            steps[f"{k}_n"] = ops.get(k, {}).get("n", "")
            steps[f"{k}_s"] = ops.get(k, {}).get("s", "")
        out.append({"rtt_ms": r["rtt_ms"], "tool": tool, "way": way, "seed": r["seed"],
                    "right": r["right"], "error": r["error"] or "",
                    "wall_s": r["wall_s"], "simulation_s": r["sim_s"],
                    "rounds": r.get("rounds", ""), "simulations": r["simulations"],
                    **steps, "polls": r.get("polls", ""),
                    "waiting_to_be_read_s": (round(sum(r["waited_s"]), 4)
                                             if "waited_s" in r else ""),
                    "tool_calls": r.get("tool_calls", ""),
                    "tool_calls_least": r.get("tool_calls_least", ""),
                    "power_w": ((r.get("best") or {}).get("metrics") or {}).get("power_w", ""),
                    "same_points": c.get("same_points"),
                    "scripts_arrived_as_sent": c.get("scripts_arrived_as_sent"),
                    "reads_match_disk": c.get("reads_match_disk"),
                    "meets_spec": r.get("meets_spec"),
                    "meets_spec_on_check": r.get("meets_on_check")})
    return out


def design_race_figure(d: dict, path: Path) -> None:
    """Time to a proposal through each tool over the delayed link; of it, the
    time on the channel; then the tool calls an agent makes for the job."""
    far, cfg, left = _dr_far(d), d["config"], 16
    title = f"Sizing the 5T OTA through each tool, over a {far} ms round trip"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>SKY130 with ngspice: Bayesian "
            f"optimisation, at most {cfg['budget']} simulations in rounds of {cfg['batch']}. "
            f"Median of {cfg['seeds']} seeds.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Shorter is faster. Against a stand-in "
            "Virtuoso, not a real one.</text>"]
    desc: list[str] = []
    lanes = [(lane, _dr_sum(d, far, lane)) for lane in DR_LANES]
    lanes = [(lane, s) for lane, s in lanes if s and s["wall_s"] is not None]
    y = 108
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Time to a "
                f"proposal<tspan font-weight='normal' fill='{INK_2}'>: from the first round "
                "to the proposal</tspan></text>")
    bars = [(*_dr_name(d, lane), TOOL_COLOURS[_dr_name(d, lane)[0]], s["wall_s"], "")
            for lane, s in lanes]
    y = _tx_bars(body, desc, bars, y, "Time to a proposal", _s)
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Of it, on the "
                f"channel<tspan font-weight='normal' fill='{INK_2}'>: the scripts, the starts, "
                "the logs and the tables</tspan></text>")
    bars = []
    for lane, s in lanes:
        tool, way = _dr_name(d, lane)
        extra = "" if s.get("waited_s") is None else f", and {_s(s['waited_s'])} waiting"
        bars.append((tool, way, TOOL_COLOURS[tool], s["bridge_s"], extra))
    y = _tx_bars(body, desc, bars, y, "On the channel", _s)
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Tool calls the "
                f"agent makes<tspan font-weight='normal' fill='{INK_2}'>: for the same job"
                "</tspan></text>")
    bars = []
    for lane, s in lanes:
        tool, way = _dr_name(d, lane)
        colour = TOOL_COLOURS[tool]
        way = way if tool == "Bifrost" else "a call per step"
        bars.append((tool, way, colour, s["tool_calls"], ""))
        if s["tool_calls_least"] != s["tool_calls"]:
            bars.append((tool, f"{way}, no logs", colour, s["tool_calls_least"], ""))
    y = _tx_bars(body, desc, bars, y, "Tool calls",
                 lambda v: f"{v:.0f} call{'s' * (round(v) != 1)}")
    _legend(body, left, y)
    notes = [(INK_2, "Waiting: from a round ending to the mission reading it. Every other "
                     "lane read each log the\nmoment its round ended (the harness knew "
                     "when): a floor no agent reaches."),
             (INK_2, "By hand, no logs: an agent that never reads a round's log. A call "
                     "per step: each step one call."),
             (INK_2, "virtuoso-bridge-lite and skillbridge were given Bifrost's OCEAN script, "
                     "table parser and\noptimiser; an agent on either would write all three."),
             (INK_2, "OCEAN was played by the harness with ngspice. No model is in the loop: "
                     "calls are counted.")]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, "fig-design-race", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def design_race_table(d: dict) -> str:
    lines = ["| Round trip | Tool | Way | Right | Time to a proposal | Simulating | "
             "On the channel: steps, time | Looks per round | Waiting to be read | "
             "Tool calls | Power | Gap to the reference |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for rtt in sorted({c["rtt_ms"] for c in d["conditions"]}):
        for lane in DR_LANES:
            s = _dr_sum(d, rtt, lane)
            if not s:
                continue
            tool, way = _dr_name(d, lane)
            where = "loopback" if rtt == 0 else f"{rtt} ms"
            right = f"{s['right']} of {s['n']}" if s["right"] == s["n"] else \
                f"**{s['right']} of {s['n']}**"
            if s["wall_s"] is None:
                lines.append(f"| {where} | {tool} | {way} | {right} |" + " |" * 8)
                continue
            looks = _dr_med(d, rtt, lane, lambda r: r["polls"] / r["rounds"]
                            if r.get("polls") is not None else None)
            calls = f"{s['tool_calls']:g}"
            if s["tool_calls_least"] != s["tool_calls"]:
                calls += f" ({s['tool_calls_least']:g} reading no log)"
            power = _dr_med(d, rtt, lane, _dr_power)
            ref = d["config"]["reference_power_w"]
            gap = None if power is None or not ref else 100 * (power - ref) / ref
            lines.append(
                f"| {where} | {tool} | {way} | {right} | {_s(s['wall_s'])} | "
                f"{_s(s['sim_s'])} | {s['steps']:g}, {_s(s['bridge_s'])} | "
                f"{'' if looks is None else f'{looks:.2g}'} | "
                f"{'' if s['waited_s'] is None else _s(s['waited_s'])} | {calls} | "
                f"{'' if power is None else f'{power * 1e6:.1f} µW'} | "
                f"{'' if gap is None else f'{gap:+.1f}%'} |")
    return "\n".join(lines)


def _dr_step_ms(d: dict, rtt: int, lane: str, kind: str) -> float | None:
    """A step's mean time over every seed's run, in ms."""
    n = s = 0.0
    for r in _dr_rows(d, rtt, lane):
        op = (r.get("ops") or {}).get(kind)
        if op and r["wall_s"] is not None:
            n += op["n"]
            s += op["s"]
    return 1000 * s / n if n else None


def _dr_trips(ms: float | None, rtt: int, unit: bool = True) -> str:
    """A step's time and the round trips it is worth: '110 ms (about 5
    round trips)', or with ``unit`` off '156 ms (about 8)'."""
    if ms is None:
        return "not timed"
    k = round(ms / rtt)
    return f"{ms:.0f} ms (about {k}" + (f" round trip{'s' * (k != 1)})" if unit else ")")


def _dr_optimiser(r: dict) -> float:
    """Bifrost's own work inside its tools, by hand: the tools' time less
    the channel steps they made (mostly bo_step fitting and choosing)."""
    return sum(v["s"] for v in r["tools"].values()) - _dr_channel(r)


def design_race_section(d: dict, before: dict | None, n: int, comp_n: int | None) -> str:
    far, cfg, env = _dr_far(d), d["config"], d["environment"]
    seeds = cfg["seeds"]
    commit = d["tools"]["Bifrost"]["commit"][:7]
    dirty = d["tools"]["Bifrost"].get("uncommitted_changes")
    where = f"section {comp_n}" if comp_n else "the competitor benchmark"
    rows = d["rows"]
    right, runs = sum(r["right"] for r in rows), len(rows)
    same = all(r["check"]["same_points"] for r in rows)
    sims = sorted({r["simulations"] for r in rows})
    rounds = sorted({r["rounds"] for r in rows if r.get("rounds")})
    props = d["proposals"]
    met = all(v["meets_on_check"] for v in props.values())
    ref = cfg["reference_power_w"]
    gaps = sorted(100 * (v["metrics"]["power_w"] - ref) / ref for v in props.values())
    S = {lane: _dr_sum(d, far, lane) for lane in DR_LANES}
    S0 = {lane: _dr_sum(d, 0, lane) for lane in DR_LANES}

    def w(lane: str, rtt: int = far) -> str:
        return _s((S if rtt == far else S0)[lane]["wall_s"])

    def per_round(lane: str) -> float:
        return 1000 * _dr_per_round(d, far, lane, _dr_channel)

    def step(lane: str, kind: str, unit: bool = True) -> str:
        return _dr_trips(_dr_step_ms(d, far, lane, kind), far, unit)

    sim = st.median(S[lane]["sim_s"] for lane in DR_LANES)
    opt = _dr_med(d, far, "bifrost_hand", _dr_optimiser)
    opt_round = 1000 * _dr_per_round(d, far, "bifrost_hand", _dr_optimiser)
    sim_round = 1000 * _dr_per_round(d, far, "bifrost_hand", lambda r: r["sim_s"])
    order = sorted(DR_LANES, key=lambda lane: S[lane]["wall_s"])
    names = {"bifrost_mission": "Bifrost as a mission", "bifrost_hand": "Bifrost by hand",
             "vbl": "virtuoso-bridge-lite", "skillbridge": "skillbridge"}
    fastest = names[order[0]]
    looks = _dr_med(d, far, "bifrost_mission", lambda r: r["polls"] / r["rounds"])
    wait_round = 1000 * _dr_per_round(d, far, "bifrost_mission", lambda r: sum(r["waited_s"]))
    look_ms = _dr_step_ms(d, far, "bifrost_mission", "read_log")
    hand_calls, least = S["bifrost_hand"]["tool_calls"], S["bifrost_hand"]["tool_calls_least"]
    m_calls, c_calls = S["bifrost_mission"]["tool_calls"], S["vbl"]["tool_calls"]
    sims_text = f"{sims[0]}" if len(sims) == 1 else f"{sims[0]} to {sims[-1]}"
    rounds_text = f"{rounds[0]}" if len(rounds) == 1 else f"{rounds[0]} to {rounds[-1]}"
    gap_text = (f"{gaps[0]:+.1f}%" if len(gaps) == 1 or abs(gaps[-1] - gaps[0]) < 0.05
                else f"{gaps[0]:+.1f}% to {gaps[-1]:+.1f}%")
    found = ""
    if before:
        bf = _dr_far(before)
        bm, bh = _dr_sum(before, bf, "bifrost_mission"), _dr_sum(before, bf, "bifrost_hand")
        b_wait = st.median(x for r in _dr_rows(before, bf, "bifrost_mission")
                           for x in r.get("waited_s", []))
        b_read = _dr_step_ms(before, bf, "bifrost_hand", "read_log")
        b_write = _dr_step_ms(before, bf, "bifrost_hand", "write")
        found = f"""

**Found and fixed.** The race's first run (Bifrost at commit
{before['tools']['Bifrost']['commit'][:7]}, {before['environment']['date']}) found two things in Bifrost, both fixed
before this run. A mission timed each round up to the end of the look that
found it finished, so a look's own time counted as the round's; on rounds
shorter than about ten looks the estimate climbed to ten looks' time, and
over {bf} ms the rounds waited a median {_s(b_wait)} to be read: the mission took
{_s(bm['wall_s'])} against {_s(bh['wall_s'])} by hand. And a file read over SSH took five round
trips ({b_read:.0f} ms over {bf} ms; a script written and read back, {b_write:.0f} ms): it
asked the size, read, read once more past the end and waited for the close.
A round is now timed to the start of that look, and a read takes three
round trips (CHANGELOG, 2026-12-09)."""
    return f"""## {n}. The task race, sizing: the 5T OTA through each tool

**Question.** The ROADMAP's race task 3: meet the 5T OTA's spec at least
power. Sizing is a loop of rounds, and on Virtuoso each round is four steps
on the channel: write an OCEAN script to the EDA host, start OCEAN, read its
log to see that it ended cleanly, and read its results table; then choose
the next designs. How long does the job take through Bifrost, stepped by hand
and as a mission, and through virtuoso-bridge-lite and skillbridge? Where
does the time go, and how many tool calls does an agent make?

**Setup.** The SKY130 5T OTA of section 1 (its spec, least power), sized by
Bayesian optimisation from the designer's start with a budget of
{cfg['budget']} simulations in rounds of {cfg['batch']}, for seeds 0 to {seeds - 1}; every lane ran
the same engine (`bayesopt.BayesOpt`) with the same seed. **Bifrost, as a
mission**: `mission_start`, then `mission_status`, which waits; the mission's
thread writes each script over SSH, checked by reading it back, starts OCEAN
with `ag_runOcean` over the SKILL relay, reads the log on its own schedule
and then the table over SSH. **Bifrost, by hand**: the tools an agent calls,
`bo_start` and then each round `run_ocean`, `check_sim_log` and `bo_step`,
over the same channels. **virtuoso-bridge-lite**: its SSH runner's upload and
download (OpenSSH with ControlMaster, its default) for the files, and
`execute_skill` through its tunnel and daemon to start OCEAN with
`system()`, the command `ag_runOcean` runs. **skillbridge** moves no files,
so each step is a SKILL call through its Workspace: `benchWrite` writes the
script, `system()` starts OCEAN and `benchFile` reads the log and the table;
on Virtuoso these would be procedures of the agent's own, loaded first. Both
competitors were given Bifrost's OCEAN script (`render_script`), its table
parser and its optimiser, which an agent on either would have to write.
Every lane but the mission read each log the moment its round ended (the
harness knew when): a floor no agent reaches. The rig of {where}:
one SSH server and the stand-in Virtuoso, loopback and {far} ms of round trip
added by `delay.py`, the lanes' order turned each seed. The EDA host has no
OCEAN: the stand-in passes each start to the harness, which runs the
script's runs in ngspice (SKY130, one per core) and writes the table and the
log's end as OCEAN would. Checked after the clock stopped: every lane
simulated the same points in the same order, every script arrived as sent,
every read matched the file on disk, and each proposal, simulated again
independently (section 1's check: the full model library, four times the AC
points), met the spec. Tool calls are counted as an agent would make them:
by hand, `bo_start` and three a round (two if it never reads a log); as a
mission, `mission_start` and each `mission_status`; through the other two,
four a round if each step is a call. No model is in the loop. Bifrost
commit {commit}{' (with changes not yet committed)' if dirty else ''}; {env['date']}.

![Sizing the 5T OTA through each tool](figures/design_race.svg)

*Top: median time from the first round to the proposal over {seeds} seeds,
through each tool over a {far} ms round trip (Bifrost blue,
virtuoso-bridge-lite orange, skillbridge green). Middle: of it, the time on
the channel and, for the mission, the time its rounds waited to be read.
Bottom: the tool calls an agent makes for the same job. Against a stand-in
Virtuoso, not a real one; OCEAN played by the harness with ngspice.*

**Reading.** {'Every lane simulated the same points in the same order in every seed' if same else '**Not every lane simulated the same points**'}
({sims_text} simulations in {rounds_text} rounds: the optimiser stopped when no point
was expected to improve on the best by a useful amount, before its budget),
and so proposed the same designs; {'all' if met else '**not all**'} {len(props)} proposals met the spec on the
independent check, their power there {gap_text} from the reference of section 1.
{right} of {runs} runs were right. Over {far} ms the median time to a proposal was
{w('bifrost_mission')} as a mission, {w('bifrost_hand')} stepping Bifrost by hand, {w('vbl')} through
virtuoso-bridge-lite and {w('skillbridge')} through skillbridge; {fastest} was the
fastest. In every lane about {_s(sim)} of it was ngspice, and most of the rest the
optimiser fitting its model and choosing each round: {_s(opt)} of Bifrost's by
hand, timed inside its tools ({opt_round:.0f} ms a round against {sim_round:.0f} ms of
simulation). The channel took {per_round('skillbridge'):.0f} ms a round through skillbridge, whose
every step is one SKILL call: a read took {step('skillbridge', 'read_log')}.
Through Bifrost it took {per_round('bifrost_hand'):.0f} ms a round: its files go over SFTP, a read
{step('bifrost_hand', 'read_log')} and a script written and read back to
check it {step('bifrost_hand', 'write', False)}, and the start over the relay took
{step('bifrost_hand', 'start', False)}. Through virtuoso-bridge-lite it took {per_round('vbl'):.0f} ms a round:
a read through its runner {step('vbl', 'read_log')}, an upload
{step('vbl', 'write', False)} and the start through its daemon {step('vbl', 'start', False)}. The mission
looked at a round {looks:.2g} times on average, a look taking {look_ms:.0f} ms, and its
rounds waited {wait_round:.0f} ms each to be read: it waits at least
{cfg['poll_cost_share']:g} times as long as its last look took before it looks again, so a round
of about {sim_round / 1000:.1f} s is first seen no sooner than {cfg['poll_cost_share'] * look_ms / 1000:.2g} s after it started. On
loopback a proposal took {w('bifrost_mission', 0)} as a mission, {w('bifrost_hand', 0)} by hand, {w('vbl', 0)} through
virtuoso-bridge-lite and {w('skillbridge', 0)} through skillbridge. The lanes differ most
in tool calls: an agent makes {m_calls:g} as a mission, {hand_calls:g}
stepping Bifrost by hand ({least:g} if it never reads a log) and {c_calls:g} through
either other tool, each a turn of its model; at an assumed 5 to 10 s a
turn, {c_calls:g} turns are {c_calls * 5 / 60:.0f} to {c_calls * 10 / 60:.0f} minutes, more than any lane's whole time here.{found}

{design_race_table(d)}

**What this does not show.** No real Virtuoso and no real OCEAN: the
stand-in answers the SKILL calls at once and the harness plays OCEAN, so
Virtuoso's own time to start OCEAN, and OCEAN's to load the design and
write its results, are not here. A round simulates here in about {sim_round / 1000:.1f} s;
with Spectre and a real PDK a round takes minutes, where the channel's
milliseconds and the mission's looks vanish against the simulation and the
model's turns remain. The by-hand lanes' wait is perfect, which no agent's
is: it would look at the log with a tool call of its own, or wait too long.
The other two tools were given Bifrost's script, parser and optimiser, and
their tool calls assume a call per step; an agent with a Python sandbox
could instead write the whole loop as one script against either tool's
Python API, in a few calls, having written those three itself.
skillbridge's file steps are one SKILL call each to procedures the stand-in
has and Virtuoso would not until the agent wrote them, and Virtuoso would
then do the file work in its own process. No model ran: turns are counted,
not timed. One circuit, one optimiser and one machine."""


# ------------------------------------------------- the task race, yield (4)
YR_CORNERS = ("tt", "ss", "ff", "sf", "fs")


def _yr_reference() -> dict | None:
    return _load("yield_reference.json")


def yield_race_rows(d: dict) -> list[dict]:
    out = []
    for r in d["rows"]:
        tool, way = _dr_name(d, r["lane"])
        ops, c = r.get("ops") or {}, r.get("check") or {}
        steps = {}
        for k in DR_STEPS:
            steps[f"{k}_n"] = ops.get(k, {}).get("n", "")
            steps[f"{k}_s"] = ops.get(k, {}).get("s", "")
        corners = ((r.get("judged") or {}).get("corners")) or {}
        est = {f"{k}_estimate": (corners.get(k) or {}).get("estimate", "") for k in YR_CORNERS}
        out.append({"rtt_ms": r["rtt_ms"], "tool": tool, "way": way, "seed": r["seed"],
                    "right": r["right"], "error": r["error"] or "",
                    "wall_s": r["wall_s"], "simulation_s": r["sim_s"],
                    "rounds": r.get("rounds", ""), "simulations": r["simulations"],
                    **steps, "polls": r.get("polls", ""),
                    "waiting_to_be_read_s": (round(sum(r["waited_s"]), 4)
                                             if "waited_s" in r else ""),
                    "tool_calls": r.get("tool_calls", ""),
                    "tool_calls_least": r.get("tool_calls_least", ""), **est,
                    "largest_error": (r.get("judged") or {}).get("largest_error", ""),
                    "intervals_covering": (r.get("judged") or {}).get("covered", ""),
                    "same_points": c.get("same_points"),
                    "scripts_arrived_as_sent": c.get("scripts_arrived_as_sent"),
                    "reads_match_disk": c.get("reads_match_disk")})
    return out


def yield_race_figure(d: dict, path: Path) -> None:
    """Time to the five estimates through each tool over the delayed link; of
    it, the time on the channel; then the tool calls an agent makes."""
    far, cfg, left = _dr_far(d), d["config"], 16
    title = f"Five 5-sigma estimates through each tool, over a {far} ms round trip"
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>The SKY130 5T OTA's offset at "
            f"{len(cfg['corners'])} corners, importance sampling to 10 %. Median of "
            f"{cfg['seeds']} seed{'s' * (cfg['seeds'] != 1)}.</text>",
            f"<text x='{left}' y='70' fill='{INK}'>Shorter is faster. Against a stand-in "
            "Virtuoso, not a real one.</text>"]
    desc: list[str] = []
    lanes = [(lane, _dr_sum(d, far, lane)) for lane in DR_LANES]
    lanes = [(lane, s) for lane, s in lanes if s and s["wall_s"] is not None]
    y = 108
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Time to the "
                f"estimates<tspan font-weight='normal' fill='{INK_2}'>: from the first round "
                "to the last corner's answer</tspan></text>")
    bars = [(*_dr_name(d, lane), TOOL_COLOURS[_dr_name(d, lane)[0]], s["wall_s"], "")
            for lane, s in lanes]
    y = _tx_bars(body, desc, bars, y, "Time to the estimates", _s)
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Of it, on the "
                f"channel<tspan font-weight='normal' fill='{INK_2}'>: the scripts, the starts, "
                "the logs and the tables</tspan></text>")
    bars = []
    for lane, s in lanes:
        tool, way = _dr_name(d, lane)
        extra = "" if s.get("waited_s") is None else f", and {_s(s['waited_s'])} waiting"
        bars.append((tool, way, TOOL_COLOURS[tool], s["bridge_s"], extra))
    y = _tx_bars(body, desc, bars, y, "On the channel", _s)
    body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>Tool calls the "
                f"agent makes<tspan font-weight='normal' fill='{INK_2}'>: for the same job"
                "</tspan></text>")
    bars = []
    for lane, s in lanes:
        tool, way = _dr_name(d, lane)
        colour = TOOL_COLOURS[tool]
        way = way if tool == "Bifrost" else "a call per step"
        bars.append((tool, way, colour, s["tool_calls"], ""))
        if s["tool_calls_least"] != s["tool_calls"]:
            bars.append((tool, f"{way}, no logs", colour, s["tool_calls_least"], ""))
    y = _tx_bars(body, desc, bars, y, "Tool calls",
                 lambda v: f"{v:.0f} call{'s' * (round(v) != 1)}")
    _legend(body, left, y)
    notes = [(INK_2, "By hand: one estimate a corner, the corners in turn. The mission and "
                     "the other two tools put\nevery unfinished corner's runs in one script "
                     "a round."),
             (INK_2, "Waiting: from a round ending to the mission reading it. Every other "
                     "lane read each log the\nmoment its round ended (the harness knew "
                     "when): a floor no agent reaches."),
             (INK_2, "virtuoso-bridge-lite and skillbridge were given Bifrost's OCEAN script, "
                     "table parser and\nestimator; an agent on either would write all three."),
             (INK_2, "OCEAN was played by the harness with ngspice. No model is in the loop: "
                     "calls are counted.")]
    y = _notes(body, left, y + 26, notes)
    out = _svg(FIG_W, y - 8, "fig-yield-race", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def _yr_estimates(d: dict) -> dict[str, list[dict]]:
    """Each corner's estimate per seed (every lane's is the same: checked)."""
    far = _dr_far(d)
    out: dict[str, list[dict]] = {c: [] for c in YR_CORNERS}
    for r in sorted(_dr_rows(d, far, "bifrost_mission"), key=lambda r: r["seed"]):
        for c in YR_CORNERS:
            j = ((r.get("judged") or {}).get("corners") or {}).get(c)
            if j and j.get("estimate"):
                out[c].append({"seed": r["seed"], **j})
    return out


def yield_estimates_figure(d: dict, path: Path) -> None:
    """Each corner's estimate over the reference, one point per seed, with
    its 95 % interval; the band is the tolerance a right answer meets."""
    W, left, top, ph = FIG_W, 70, 92, 230
    lo, hi = 0.6, 1.4
    holds, misses = "#3d3d3d", "#c9302c"
    pw = W - left - 24
    tol = d["config"]["tolerance"]
    ref = d["reference"]
    est = _yr_estimates(d)
    n = len(next(iter(est.values())))
    title = "Each corner's estimate against the reference"
    body = [f"<text x='16' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='16' y='52' fill='{INK_2}'>One point a seed ({n} seed{'s' * (n != 1)}): "
            "the estimate over the reference, with its 95 % interval.</text>",
            f"<text x='16' y='70' fill='{INK}'>The band: within {100 * tol:.0f} %, a right answer. "
            "The line: the reference.</text>"]
    desc: list[str] = []

    def sy(r: float) -> float:
        return top + ph * (1 - (min(max(r, lo), hi) - lo) / (hi - lo))

    body.append(f"<rect x='{left}' y='{sy(1 + tol):.1f}' width='{pw}' "
                f"height='{sy(1 - tol) - sy(1 + tol):.1f}' fill='#f1f1f1'/>")
    for r in (0.6, 0.8, 1.0, 1.2, 1.4):
        style = f"stroke='{INK_2}'" if r == 1.0 else f"stroke='{GRID}'"
        body.append(f"<line x1='{left}' x2='{left + pw}' y1='{sy(r):.1f}' y2='{sy(r):.1f}' "
                    f"{style}/>")
        body.append(f"<text x='{left - 8}' y='{sy(r) + 4:.1f}' text-anchor='end' "
                    f"fill='{INK_2}'>{r:.1f}</text>")
    block = pw / len(YR_CORNERS)
    for k, c in enumerate(YR_CORNERS):
        bx = left + k * block
        truth = ref["failure_probability"][c]
        pts = est[c]
        covered = sum(p["covered"] for p in pts)
        for i, p in enumerate(pts):
            x = bx + block * (i + 1) / (len(pts) + 1)
            clo, chi = p["ci95"]
            colour = holds if p["covered"] else misses
            fill = colour if p["covered"] else "white"
            tip = (f"{c}, seed {p['seed']}: {p['estimate']:.3g} against {truth:.3g} "
                   f"({100 * p['error']:+.1f} %), interval {clo:.3g} to {chi:.3g}")
            body.append(f"<line x1='{x:.1f}' x2='{x:.1f}' y1='{sy(clo / truth):.1f}' "
                        f"y2='{sy(chi / truth):.1f}' stroke='{colour}' stroke-width='2' "
                        f"stroke-linecap='round'><title>{_esc(tip)}</title></line>")
            body.append(f"<circle cx='{x:.1f}' cy='{sy(p['estimate'] / truth):.1f}' r='4.5' "
                        f"fill='{fill}' stroke='{colour if fill == 'white' else 'white'}' "
                        f"stroke-width='2'><title>{_esc(tip)}</title></circle>")
            desc.append(tip)
        if k:
            body.append(f"<line x1='{bx:.1f}' x2='{bx:.1f}' y1='{top}' y2='{top + ph}' "
                        f"stroke='{HAIR}'/>")
        body.append(f"<text x='{bx + block / 2:.1f}' y='{top + ph + 22}' text-anchor='middle' "
                    f"font-weight='bold' fill='{INK}'>{c}</text>")
        for j, line in enumerate((f"{truth:.3g}", f"{ref['sigma'][c]:.2f} sigma",
                                  f"held {covered} of {len(pts)}")):
            body.append(f"<text x='{bx + block / 2:.1f}' y='{top + ph + 40 + 17 * j}' "
                        f"text-anchor='middle' fill='{INK_2}'>{line}</text>")
    body.append(f"<text transform='translate({left - 44},{top + ph / 2}) rotate(-90)' "
                f"text-anchor='middle' fill='{INK}'>estimate / reference</text>")
    y = top + ph + 122
    body.append(f"<circle cx='{left + 6}' cy='{y - 4}' r='4.5' fill='{holds}'/>")
    body.append(f"<text x='{left + 16}' y='{y}' fill='{INK}'>an estimate whose interval "
                "holds the reference</text>")
    if any(not p["covered"] for pts in est.values() for p in pts):
        body.append(f"<circle cx='{left + 336}' cy='{y - 4}' r='4' fill='white' "
                    f"stroke='{misses}' stroke-width='2'/>")
        body.append(f"<text x='{left + 346}' y='{y}' fill='{INK}'>one whose interval "
                    "misses it</text>")
    y = _notes(body, 16, y + 30, [
        (INK_2, "Every lane simulated the same points and so gave the same estimate; the "
                "reference is line sampling\nwith quadrature (benchmark/yield/sky130_offset.py), "
                "a different method. Below each corner: the\nreference failure rate, its "
                "sigma, and how many seeds' intervals held it.")])
    out = _svg(W, y - 8, "fig-yield-estimates", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def yield_race_table(d: dict) -> str:
    lines = ["| Round trip | Tool | Way | Right | Time to the estimates | Simulating | "
             "Rounds | On the channel: steps, time | Looks per round | Waiting to be read | "
             "Tool calls |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for rtt in sorted({c["rtt_ms"] for c in d["conditions"]}):
        for lane in DR_LANES:
            s = _dr_sum(d, rtt, lane)
            if not s:
                continue
            tool, way = _dr_name(d, lane)
            where = "loopback" if rtt == 0 else f"{rtt} ms"
            right = f"{s['right']} of {s['n']}" if s["right"] == s["n"] else \
                f"**{s['right']} of {s['n']}**"
            if s["wall_s"] is None:
                lines.append(f"| {where} | {tool} | {way} | {right} |" + " |" * 7)
                continue
            looks = _dr_med(d, rtt, lane, lambda r: r["polls"] / r["rounds"]
                            if r.get("polls") is not None else None)
            calls = f"{s['tool_calls']:g}"
            if s["tool_calls_least"] != s["tool_calls"]:
                calls += f" ({s['tool_calls_least']:g} reading no log)"
            lines.append(
                f"| {where} | {tool} | {way} | {right} | {_s(s['wall_s'])} | "
                f"{_s(s['sim_s'])} | {s['rounds']:g} | {s['steps']:g}, {_s(s['bridge_s'])} | "
                f"{'' if looks is None else f'{looks:.2g}'} | "
                f"{'' if s['waited_s'] is None else _s(s['waited_s'])} | {calls} |")
    return "\n".join(lines)


def yield_reference_table(ref: dict, d: dict) -> str:
    est = _yr_estimates(d)
    plain = d["plain_monte_carlo"]["by_corner"]
    checks = {k["corner"]: k for k in ref["method_checks"]}
    lines = ["| Corner | Systematic offset | Offset sigma | Reference failure rate | Sigma | "
             "Estimates, median error (worst) | Intervals holding it | Simulations, median "
             "| Plain Monte Carlo for the same precision | Method check at a 2 % limit |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for c in ref["corners"]:
        k = c["corner"]
        errs = [abs(p["error"]) for p in est[k]]
        sims = [p["simulations"] for p in est[k]]
        chk = checks[k]
        lines.append(
            f"| {k} | {1e3 * c['systematic_offset_v']:+.2f} mV | "
            f"{1e3 * c['offset_sigma_linear_v']:.3f} mV | {c['failure_probability']:.3g} | "
            f"{c['sigma_equivalent']:.2f} | {100 * st.median(errs):.1f} % "
            f"({100 * max(errs):.1f} %) | {sum(p['covered'] for p in est[k])} of {len(est[k])} | "
            f"{st.median(sims):,.0f} | about {plain[k]:.1e} (computed) | "
            f"{chk['quadrature']:.4g} against {chk['plain_monte_carlo']:.4g} "
            f"({chk['plain_ci95'][0]:.4g} to {chk['plain_ci95'][1]:.4g}) in "
            f"{chk['plain_runs']:,} runs |")
    return "\n".join(lines)


def _yr_words(x: float) -> str:
    """A large count in words: 1.3e9 -> '1.3 billion'."""
    for size, word in ((1e12, "trillion"), (1e9, "billion"), (1e6, "million")):
        if x >= size:
            return f"{x / size:.2g} {word}"
    return f"{x:,.0f}"


def yield_race_section(d: dict, before: dict | None, n: int, comp_n: int | None,
                       race_n: int | None) -> str:
    far, cfg, env = _dr_far(d), d["config"], d["environment"]
    ref = _yr_reference()
    seeds = cfg["seeds"]
    commit = d["tools"]["Bifrost"]["commit"][:7]
    dirty = d["tools"]["Bifrost"].get("uncommitted_changes")
    where = f"section {comp_n}" if comp_n else "the competitor benchmark"
    task3 = f"section {race_n}" if race_n else "race task 3"
    rows = d["rows"]
    right, runs = sum(r["right"] for r in rows), len(rows)
    same = all(r["check"]["same_points"] for r in rows)
    sims = sorted({r["simulations"] for r in rows})
    rounds = sorted({r["rounds"] for r in rows
                     if r.get("rounds") and r["lane"] != "bifrost_hand"})
    S = {lane: _dr_sum(d, far, lane) for lane in DR_LANES}
    S0 = {lane: _dr_sum(d, 0, lane) for lane in DR_LANES}

    def w(lane: str, rtt: int = far) -> str:
        return _s((S if rtt == far else S0)[lane]["wall_s"])

    def per_round(lane: str) -> float:
        return 1000 * _dr_per_round(d, far, lane, _dr_channel)

    def step(lane: str, kind: str, unit: bool = True) -> str:
        return _dr_trips(_dr_step_ms(d, far, lane, kind), far, unit)

    est = _yr_estimates(d)
    errs = [abs(p["error"]) for v in est.values() for p in v]
    covered = sum(p["covered"] for v in est.values() for p in v)
    total = sum(len(v) for v in est.values())
    rfp, rsig = d["reference"]["failure_probability"], d["reference"]["sigma"]
    worst = d["reference"]["worst_corner"]
    named = sum(1 for r in _dr_rows(d, far, "bifrost_mission")
                if (r.get("judged") or {}).get("worst") == worst)
    sim = st.median(S[lane]["sim_s"] for lane in DR_LANES)
    sims_text = f"{sims[0]:,}" if len(sims) == 1 else f"{sims[0]:,} to {sims[-1]:,}"
    rounds_text = f"{rounds[0]}" if len(rounds) == 1 else f"{rounds[0]} to {rounds[-1]}"
    hand_rounds = _dr_med(d, far, "bifrost_hand", lambda r: r["rounds"])
    looks = _dr_med(d, far, "bifrost_mission", lambda r: r["polls"] / r["rounds"])
    wait_round = 1000 * _dr_per_round(d, far, "bifrost_mission", lambda r: sum(r["waited_s"]))
    hand_calls, least = S["bifrost_hand"]["tool_calls"], S["bifrost_hand"]["tool_calls_least"]
    m_calls, c_calls = S["bifrost_mission"]["tool_calls"], S["vbl"]["tool_calls"]
    order = sorted(DR_LANES, key=lambda lane: S[lane]["wall_s"])
    names = {"bifrost_mission": "Bifrost as a mission", "bifrost_hand": "Bifrost by hand",
             "vbl": "virtuoso-bridge-lite", "skillbridge": "skillbridge"}
    plain = d["plain_monte_carlo"]
    sig = cfg["variations"]
    lim = cfg["spec"]["offset_v"]["max"]
    mc_lo = min(k["plain_runs"] for k in ref["method_checks"])
    agree = all(k["agrees"] for k in ref["method_checks"])
    quad = max(c["quadrature_change_5_to_7"] for c in ref["corners"])
    spread = max(g["c_max"] - g["c_min"] for c in ref["corners"] for s_ in c["sides"]
                 for g in s_["quadrature"] if s_["side"].startswith("below"))
    biggest = cfg["batch"] * len(cfg["corners"])
    second = max((c for c in rfp if c != worst), key=lambda c: rfp[c])
    gap = 1 - rfp[second] / rfp[worst]
    if named == seeds:
        runner_up = (f"named worst in all {seeds} seeds; {second} ({rfp[second]:.3g}) is "
                     f"{100 * gap:.0f} % below it")
    else:
        runner_up = (f"named worst in {named} of {seeds} seeds; {second} "
                     f"({rfp[second]:.3g}), {100 * gap:.0f} % below it, less than two of the "
                     f"{100 * cfg['target']:.0f} % half-widths the estimates aim for, "
                     "in the others")
    found = ""
    if before:
        bm = before["rows"][[r["lane"] for r in before["rows"]].index("bifrost_mission")]
        others = [r["wall_s"] for r in before["rows"] if r["lane"] != "bifrost_mission"]
        found = f"""

**Found and fixed.** The race's first run (one seed, loopback; Bifrost at
commit {before['tools']['Bifrost']['commit'][:7]}) found the mission taking {_s(bm['wall_s'])} where every
other lane took {_s(min(others))} to {_s(max(others))}: its rounds waited {_s(sum(bm['waited_s']))} in all to be
read, up to {_s(max(bm['waited_s']))} each. The mission scaled the last timed round's time to
the next round's runs, as if all of it were the runs'. Part of a round's
time is fixed (here the models loading, about 0.08 s a process; on
Virtuoso, OCEAN starting and the netlist), so after a 10-run search round
of about 0.2 s each 1,250-run sampling round of about 0.7 s seemed to need
25 s. A round is now expected to take the shorter of the last timed
round's time and that time scaled to its runs, and the looks back off from
there (CHANGELOG, 2026-12-09)."""
    return f"""## {n}. The task race, yield: a 5-sigma failure rate at 5 corners

**Question.** The ROADMAP's race task 4: how often does the amplifier fail
its spec at each of five corners, when the answer is a few in ten million?
Plain Monte Carlo, which needs nothing but a bridge, would need about
{_yr_words(plain['by_corner'][worst])} simulations at the worst corner for an answer within
{100 * cfg['target']:.0f} % (computed, not run). Importance sampling needs a few thousand a corner. How
long does the job take through Bifrost, as a mission and stepped by hand,
and through virtuoso-bridge-lite and skillbridge; is the answer right; and
how many tool calls does an agent make?

**Setup.** The 5T OTA {task3}'s mission proposed for seed 0, in section 1's
unity-gain bench: its input-referred offset, V(out) - V(inp) at the
operating point, systematic part included. The variation is a threshold
shift on each of the four devices that set the offset, the input pair and
the load mirror, each a DC source in series with the gate, with sigma
A_VT / sqrt(2 W L): {1e3 * sig['dvt_m1']['sigma']:.3g} mV on the input pair and {1e3 * sig['dvt_m3']['sigma']:.3g} mV on the load, from an
assumed A_VT of 5 mV um. That constant is an assumption of this benchmark,
not SKY130's mismatch model. The spec: the offset within +/- {1e3 * lim:g} mV. The
corners: tt, ss, ff, sf and fs at 27 C. Each corner is estimated by
importance sampling (`highsigma.HighSigma`) until its 95 % interval is
within {100 * cfg['target']:.0f} % of the estimate, seeded seed + i at the i-th corner, for
seeds 0 to {seeds - 1}. **Bifrost, as a mission**: `high_sigma_mission` with the five
corners and a budget of {cfg['mission_budget']:,} simulations (the most, so only each
corner's target stops it), then `mission_status`, which waits; one script
a round holds every unfinished corner's runs. **Bifrost, by hand**: one
`high_sigma_start` a corner, then each round `run_ocean`, `check_sim_log`
and `high_sigma_step`, the corners in turn (one OCEAN at a time, one
licence, as the mission uses). **virtuoso-bridge-lite** and **skillbridge**:
the four steps of a round through their own means, as in {task3}, one
script a round for every unfinished corner, as the mission writes it. Both
were given Bifrost's OCEAN script, table parser and estimator
(`mission.make_estimating`, the mission's engine), which an agent on either
would have to write. Every lane but the mission read each log the moment
its round ended. The rig of {where}, loopback and {far} ms. The EDA host has
no OCEAN: the harness plays it, taking each run's corner from the script's
`modelFile` line and its threshold shifts from its row's tags, and runs
the runs in ngspice, many operating points in one ngspice, one per core
(reltol 1e-6: at ngspice's default of 1e-3 the offset carried up to 12 uV
of noise from run to run, enough to upset the reference's finite
differences). Checked after the clock stopped: every lane simulated the
same points at every corner in the same order, every script arrived as
sent, every read matched the file on disk, and every corner's estimate was
within {100 * cfg['tolerance']:.0f} % of the reference (twice the target: an honest interval misses
that by chance about once in 10,000). Bifrost commit {commit}{' (with changes not yet committed)' if dirty else ''}; {env['date']}.

**The reference.** Computed apart, by a different method
(`benchmark/yield/sky130_offset.py`): line sampling with Gauss-Hermite
quadrature. For each corner and each side of the limit, the most probable
failure point is found (HL-RF iteration); on a grid of lines across its
direction, the distance along each line at which the offset reaches the
limit is found by the secant method, and the failure rate is the weighted
sum of the normal tail beyond each. On 27, 125 and 343 lines it agreed to
{'six figures' if quad < 1e-5 else f'{100 * quad:.2g} %'}: the boundary is almost a plane (every line's distance within
{spread:.3f} sigma of the others). The method was checked where plain Monte
Carlo reaches: at a limit failing about 2 % of the time, against at least
{mc_lo:,} plain runs a corner, it {'agreed at every corner' if agree else '**did not agree at every corner**'} (table below).

![Five 5-sigma estimates through each tool](figures/yield_race.svg)

*Top: median time from the first round to the last corner's estimate over
{seeds} seeds, through each tool over a {far} ms round trip (Bifrost blue,
virtuoso-bridge-lite orange, skillbridge green). Middle: of it, the time on
the channel and, for the mission, the time its rounds waited to be read.
Bottom: the tool calls an agent makes for the same job. Against a stand-in
Virtuoso, not a real one; OCEAN played by the harness with ngspice.*

![Each corner's estimate against the reference](figures/yield_race_estimates.svg)

*Each corner's estimate over the reference, one point a seed, with its 95 %
interval (a filled dot: the interval holds the reference; a hollow red one:
it misses). The shaded band is +/- {100 * cfg['tolerance']:.0f} %, a right answer. Below each
corner, the reference failure rate, its sigma, and how many seeds' intervals
held it.*

**Reading.** {'Every lane simulated the same points at every corner in every seed' if same else '**Not every lane simulated the same points**'}
({sims_text} simulations; {rounds_text} rounds with every corner in one script, a median of
{hand_rounds:g} stepping the corners in turn), and so gave the same estimates.
Every estimate was within {100 * max(errs):.1f} % of the reference (median {100 * st.median(errs):.1f} %), and its 95 %
interval held the reference in {covered} of {total} estimates, about what 95 % intervals should. {right} of {runs} runs
were right. The worst corner is {worst} ({rfp[worst]:.3g}, {rsig[worst]:.2f} sigma),
{runner_up}. Over {far} ms the median time to the five estimates was
{w('bifrost_mission')} as a mission, {w('bifrost_hand')} stepping Bifrost by hand, {w('vbl')} through
virtuoso-bridge-lite and {w('skillbridge')} through skillbridge; {names[order[0]]} was the
fastest. In every lane about {_s(sim)} of it was ngspice; the rest is the
estimator choosing each round's samples, the harness playing OCEAN, and the
channel. The channel took {per_round('bifrost_mission'):.0f} ms a round for the mission, whose
scripts hold up to {biggest:,} runs (writing one and reading it back took
{step('bifrost_mission', 'write')}), {per_round('skillbridge'):.0f} ms through
skillbridge and {per_round('vbl'):.0f} ms through virtuoso-bridge-lite (a read through its
runner {step('vbl', 'read_log')}). Stepped by hand, Bifrost writes one script a
corner, so {hand_rounds:g} rounds instead of {rounds_text}, and {per_round('bifrost_hand'):.0f} ms on the channel each. The
mission looked at a round {looks:.2g} times on average, and its rounds waited
{wait_round:.0f} ms each to be read: a look reads the log ({step('bifrost_mission', 'read_log')}),
and after one that finds the round still running, the next waits at least
{cfg['poll_cost_share']:g} times as long as that look took, so that looking takes at most a
fifth of the channel's time. The other lanes read each log the moment its
round ended, a floor no agent reaches. That wait, {_s(S['bifrost_mission']['waited_s'])} in all, is more
than the {_s(S['bifrost_mission']['wall_s'] - S['skillbridge']['wall_s'])} by which the mission trailed skillbridge; a look that waited
on the box for the round to end would read it within about a round trip of
its end (not built). On loopback the estimates took {w('bifrost_mission', 0)} as a
mission, {w('bifrost_hand', 0)} by hand, {w('vbl', 0)} through virtuoso-bridge-lite and {w('skillbridge', 0)}
through skillbridge. An agent makes {m_calls:g} tool calls as a mission,
{hand_calls:g} stepping Bifrost by hand ({least:g} if it never reads a log) and {c_calls:g}
through either other tool, each a turn of its model; at an assumed 5 to 10 s
a turn, {hand_calls:g} turns are {hand_calls * 5 / 60:.0f} to {hand_calls * 10 / 60:.0f} minutes. Plain Monte Carlo for the same
precision: about {_yr_words(plain['total'])} simulations at the five corners (computed).{found}

{yield_race_table(d)}

{yield_reference_table(ref, d)}

**What this does not show.** No real Virtuoso and no real OCEAN: the
stand-in answers at once and the harness plays OCEAN, so OCEAN's own start,
netlist and results are not here, and a run takes about half a millisecond
in a shared ngspice where Spectre takes a tenth of a second or more: on
Virtuoso the simulations would dominate and the channel would vanish. The
variation is four threshold shifts with an assumed Pelgrom constant, not
SKY130's own mismatch model; with it the failure boundary is almost a
plane, which importance sampling handles well (section 3 has curved and
two-sided boundaries; a region the search does not find is not in the
estimate). The other two tools were given Bifrost's script, parser and
estimator, and their tool calls assume a call per step; an agent with a
Python sandbox could write the loop as one script against either, having
written those three itself. The by-hand lanes' wait is perfect, which no
agent's is. No model ran: turns are counted, not timed. One circuit, one
estimator and one machine."""


# ------------------------------------------------------------------ report
def write_csv(path: Path, rows: list[dict]) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def _natural(payload: str) -> str:
    """'netlist text, 20 kB' -> 'the 20 kB netlist', for running prose."""
    kind, size = payload.split(", ")
    return {"netlist text": f"the {size} netlist", "random bytes": f"{size} of random bytes",
            "PSF-style text": f"the {size} PSF-style text"}.get(kind, payload)


def _trials(n: int) -> str:
    return "one trial" if n == 1 else f"{n} trials"


def _gap(g: float | None) -> str:
    return "without a design that meets the spec" if g is None else \
        f"{g:.2f} % above the reference"


def _sky_reading(sky: dict) -> str:
    f = sky130_facts(sky)
    parts = []
    for c in sky["circuits"]:
        b, o = f[(c["circuit"], "bayesian")], f[(c["circuit"], "pattern_search")]

        def first(x):
            if x["first_med"] is None:
                return "never met the spec"
            met = "" if x["met"] == x["n"] else f" (in the {x['met']} of {x['n']} trials that did)"
            return (f"first met the spec after a median of {_fmt(x['first_med'])} simulations "
                    f"in {_fmt(x['first_round_med'])} rounds{met}")

        def end(x):
            if x["gap_med"] is None:
                return "no design that meets the spec"
            failed = (f", counting the {_trials(x['gap_failed'])} that never met the spec "
                      "as worse than any other" if x["gap_failed"] else "")
            among = " among those that met it" if x["gap_failed"] else ""
            return (f"ended a median {x['gap_med']:.2f} % above the reference{failed} "
                    f"(worst {x['gap_max']:.2f} %{among}), within 2 % in "
                    f"{x['w2']} of {x['n']} trials")
        parts.append(
            f"**{c['title']}.** Bayesian optimisation {first(b)} and {end(b)}. "
            f"The pattern search {first(o)} and {end(o)}. From the designer's start, "
            f"the pattern search ended {_gap(o['designer_gap'])} and Bayesian optimisation "
            f"{_gap(b['designer_gap'])}.")
    return "\n\n".join(parts)


def report(opt: dict, hs: dict, sky: dict | None, before: dict | None,
           ch: dict | None, comp: dict | None = None, tasks: dict | None = None,
           mirror: dict | None = None, tx: dict | None = None,
           missions: dict | None = None, missions_before: dict | None = None,
           race: dict | None = None, race_before: dict | None = None,
           yrace: dict | None = None, yrace_before: dict | None = None) -> str:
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
    sky_done = bool(sky and sky.get("complete"))
    ch_done = bool(ch and ch.get("complete"))
    status = [
        "| Part | Status | What the numbers are |", "|---|---|---|",
        ("| Design tasks on a real PDK: 5T OTA, two-stage OTA | "
         + ("measured | ngspice simulations with SKY130 device models; every final design "
            "re-simulated independently |" if sky_done else "not measured yet | |")),
        ("| Design tasks: LDO, comparator | dropped | the owner's decision (2026-12-05): "
         "the two OTAs are enough |"),
        ("| Sizing on formulas with a known optimum | measured | evaluations of analytic "
         "circuit models (square-law OTAs), not simulations |"),
        ("| High-sigma yield against exact failure rates | measured | full runs on formulas "
         "whose failure rate is known exactly |"),
        ("| Channels: bytes/s, frames/s, error rate, before and after Channel v2 | "
         + ("measured, loopback | the server's own channel code on a live Xvnc desktop, the VNC "
            "server and client on one machine, so no network latency |"
            if ch_done else "not measured yet | needs the live Xvnc rig |")),
        ("| Against virtuoso-bridge-lite and skillbridge: commands, files and SKILL calls | "
         + ("measured, loopback and a 20 ms round trip | each tool's own code over one SSH "
            "server; SKILL calls against a stand-in Virtuoso, not a real one |"
            if comp else "not measured | how each works is cited from its own pages |")),
        ("| The task race, scripted: whole tasks through each tool | "
         + ("measured, loopback and a 20 ms round trip | the same SKILL calls through each "
            "tool, with no model, over SSH and (the review) with SSH closed; against a "
            "stand-in Virtuoso, not a real one |"
            if tasks else "not measured yet | |")),
        ("| The schematic mirror: one cell read again and again over a review | "
         + ("measured, loopback and a 20 ms round trip | a scripted review through Bifrost "
            "with the mirror on (the change stamp confirmed and not), every read checked "
            "and off, the same for one instance, and through the other two tools; "
            "Virtuoso's own reads counted; against a stand-in Virtuoso, not a real one |"
            if mirror else "not measured yet | |")),
        ("| One-trip transactions: many edits committed in one round trip | "
         + ("measured, loopback and a 20 ms round trip | one transaction of 4, 50 and 200 "
            "changes through Bifrost in one call and a change at a time, and the same edits "
            "through the other two tools; Virtuoso's saves counted; against a stand-in "
            "Virtuoso, not a real one |"
            if tx else "not measured yet | |")),
        ("| Missions: a sizing job handed over in one call | "
         + ("measured, SKY130 with ngspice | the class the mission tools run, against the "
            "same rounds stepped by hand, for each seed, under the old and the timed look "
            "schedule; ngspice called directly, not through Virtuoso and OCEAN |"
            if missions else "not measured yet | |")),
        ("| The task race, sizing: the 5T OTA through each tool | "
         + ("measured, loopback and a 20 ms round trip | Bifrost as a mission and by hand "
            "against virtuoso-bridge-lite and skillbridge, each round's files and OCEAN "
            "start through each tool's own means; SKY130 with ngspice playing OCEAN, "
            "against a stand-in Virtuoso, not a real one |"
            if race else "not measured yet | |")),
        ("| The task race, yield: a 5-sigma failure rate at 5 corners | "
         + ("measured, loopback and a 20 ms round trip | Bifrost as a mission and by hand "
            "against virtuoso-bridge-lite and skillbridge, importance sampling at five "
            "corners against a reference computed by another method; SKY130 with ngspice "
            "playing OCEAN, threshold shifts with an assumed mismatch constant, against a "
            "stand-in Virtuoso, not a real one |"
            if yrace else "not measured yet | |")),
    ]
    out = ["""# Bifrost benchmark: what is measured so far

Generated by `benchmark/summarise.py` from `benchmark/results/*.json`; every
number below is read from those files. Nothing here was run on Virtuoso: the
table says what each part is.

""" + "\n".join(status)]

    if sky_done:
        env = sky["environment"]
        c5 = next(c for c in sky["circuits"] if c["circuit"] == "ota_5t")
        c2 = next(c for c in sky["circuits"] if c["circuit"] == "two_stage")

        def spec(c):
            names = {"dc_gain_db": ("gain", "dB", 1), "ugbw_hz": ("unity-gain bandwidth", "MHz", 1e-6),
                     "phase_margin_deg": ("phase margin", "degrees", 1)}
            return ", ".join(f"{names[m][0]} at least {lim['min'] * names[m][2]:g} {names[m][1]}"
                             for m, lim in c["spec"].items())
        out.append(f"""## 1. Design tasks on SKY130: from a spec to a verified design

**Question.** Given a spec, bounds and an objective, how many simulations
does each optimiser need before it holds a design that meets the spec, how
close does it end to the lowest power that can be found, and does its claim
survive an independent re-simulation?

**Setup.** The simulator is {env['simulator'].split(' :')[0]}; the devices are
SKY130 1.8 V transistors (`{env['devices'][0]}`, `{env['devices'][1]}`) from
{re.sub(r'([0-9a-f]{8})[0-9a-f]{32}', r'\1', env['pdk'].split(', ')[-1])}, typical corner, {env['temperature_c']} °C,
{env['supply_v']} V supply. Nothing from the PDK is in this repository;
`benchmark/design/sky130.py` says how to install it. The optimisers are the
server's own classes, driven round by round as the tools drive them; the
harness calls ngspice itself, {env['cores_used']} simulation{'s' if env['cores_used'] != 1 else ''}
at a time, one per core.

- **5T OTA** ({c5['load']} load): input-pair width and length, load width and
  length, tail width and current (6 variables); {spec(c5)}.
- **Two-stage Miller OTA** ({c2['load']} load): input-pair width and length,
  first-stage current, second-stage width and current, compensation capacitor
  (6 variables); {spec(c2)}.
- Objective: least supply power, reference branches included. Each amplifier
  is biased in unity-gain feedback for DC, and its open-loop response is read
  from the other input. The reference currents are ideal sources into
  diode-connected SKY130 devices.
- {c5['trials']} trials per circuit: the designer's start, then random starts
  inside the bounds that produce every number the spec needs (the pattern
  search refuses a start that does not, as the server does). Budget
  {c5['budget']} simulations per trial for both methods; a round under way when
  the budget is reached is finished.
- The reference is the lowest power any run found, polished by a further
  pattern search from it: {c5['reference']['value'] * 1e6:.2f} µW (5T) and
  {c2['reference']['value'] * 1e6:.2f} µW (two-stage). It is the best known,
  not a proven optimum.

{sky130_table(sky)}

{sky130_time_table(sky)}

![Gap to the reference against simulations, SKY130](figures/design_sky130.svg)

*Gap between the best design that meets the spec and the reference, after
each simulation: median of {c5['trials']} trials (line) and the middle half
(shading). Before a trial holds a design that meets the spec its gap is
undefined; the line starts once more than half of the trials have one.*

{_sky_reading(sky)}

**Independent re-simulation.** Every final design, and the reference, was
simulated again with the whole SKY130 library (`.lib ... tt`) instead of the
slim include, {sky['check']['ac_points_per_decade']} AC points per decade
instead of {sky['loop']['ac_points_per_decade']}, and `{sky['check']['options']}`.

{sky130_check_table(sky)}

{sky130_flip_text(sky)}

The lowest-power designs found:

{sky130_reference_table(sky)}

**What this does not show.** This is ngspice with an open PDK, not Spectre
with a foundry kit, and the harness calls the simulator directly, so the
times leave out OCEAN, Virtuoso and the channel. One corner and one
temperature, no mismatch: a design sitting on its limits at the typical
corner will miss them elsewhere, which is what the corner and Monte Carlo
tools are for. The reference currents are ideal.""")

    out.append(f"""## {2 if sky_done else 1}. Sizing on formulas with a known optimum

**Question.** Given the same bench, bounds, spec and objective, how many
evaluations does each optimiser need, and how close to the true optimum does
it end? Here the optimum is known exactly, which a real simulator cannot
give.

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
real bench adds simulator noise and the occasional failed run (section 1
has them). The pattern search is a local method meant for fine-tuning from
a working start, and the random starts are harder for it than its intended
use. Bayesian optimisation costs its own computation, a median of
{b5['ms']:.0f} ms (5T) and {b2['ms']:.0f} ms (two-stage) per evaluation on
this machine, small against a simulation of seconds to minutes but not
zero.""")

    out.append(f"""## {3 if sky_done else 2}. High-sigma yield: does the interval mean what it says?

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
its 95 % interval; the grey line is the exact rate. Orange marks an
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
assumed Gaussian in the variables the designer exposes.""")

    n = 4 if sky_done else 3
    if ch_done:
        env = ch["environment"]
        benv = (before or {}).get("environment", {})
        px, up, shell = channel_tables(before, ch)

        def find(src, bits, payload, compress=True, stream=True):
            for e in (src or {}).get("pixel", []):
                if e["bits"] == bits and e["payload"] == payload and (
                        (e.get("compress"), e.get("stream")) in ((None, None), (compress, stream))):
                    return e
            return None

        def t(e):
            return "-" if not e or "seconds_median" not in e else f"{e['seconds_median']:.1f} s"

        def x(b, a):
            return _speedup(b, a).replace("x", " times")

        psf, net = "PSF-style text, 300 kB", "netlist text, 20 kB"
        big_b, big_a = find(before, 4, psf), find(ch, 4, psf)
        big_8 = find(ch, 8, psf)
        mid_b, mid_a = find(before, 4, net), find(ch, 4, net)
        no_gz, no_gz_st = find(ch, 4, net, False, True), find(ch, 4, net, False, False)
        eight = (ch.get("calibration") or {}).get("eight_bit") or {}
        best = max(ch["pixel"], key=lambda e: e.get("bytes_per_s_median", 0))

        def wrong(src):
            if not src:
                return "-"
            entries = src.get("pixel", []) + src.get("upload", [])
            return (f"{sum(e['errors'] for e in entries)} of "
                    f"{sum(e['attempts'] for e in entries)}")
        retries = sum(e.get("retries_total", 0) for e in ch["pixel"])
        both = []
        for pl in ("netlist text, 2 kB", net, "random bytes, 20 kB", psf):
            e8, e4 = find(ch, 8, pl), find(ch, 4, pl)
            if e8 and e4 and "seconds_median" in e8 and "seconds_median" in e4:
                both.append((pl, e8, e4))
        if eight.get("used") and both:
            quicker8 = [pl for pl, e8, e4 in both if e8["seconds_median"] < e4["seconds_median"]]
            verdict = ("and were faster for " + ", ".join(quicker8) if quicker8 else
                       "but 4 bits was faster for every payload read at both")
            pairs = "; ".join(f"{_natural(pl)} {t(e8)}" + (" at 8 bits against " if k == 0
                                                          else " against ") + t(e4)
                              + (" at 4" if k == 0 else "")
                              for k, (pl, e8, e4) in enumerate(both))
            frame = ""
            if big_8 and big_a and big_8.get("frames") and big_a.get("frames"):
                frame = (f" On the 300 kB text, 8 bits needed {_fmt(big_8['frames'])} frames "
                         f"against {_fmt(big_a['frames'])}, but each took "
                         f"{big_8['seconds_median'] / big_8['frames']:.2f} s against "
                         f"{big_a['seconds_median'] / big_a['frames']:.2f} s: an 8-bit frame's "
                         "colour codes are twice as long, so the terminal takes longer to paint "
                         "it.")
            timed = eight.get("frame_seconds") or {}
            chose = (f", timed a full frame at each depth ({timed['4']:.2f} s at 4 bits, "
                     f"{timed['8']:.2f} s at 8) and kept 8 bits, which moved more bytes per "
                     "second" if timed.get("4") and timed.get("8") else
                     ", and the channel then reads at 8 bits")
            eight_text = (f"Calibration proved 8-bit cells on this desktop (the closest two of "
                          f"the 256 colours {eight['min_separation']:,} apart, against a floor of "
                          f"300){chose}. They carry twice the "
                          f"bits of a 4-bit cell, {verdict}: {pairs}.{frame} ")
        else:
            eight_text = "Calibration did not prove 8-bit cells on this desktop. "
        notes = " ".join(ch.get("notes", []) + (before or {}).get("notes", []))
        sh_b, sh_a = (before or {}).get("shell"), ch.get("shell")
        shell_text = ""
        if sh_b and sh_a and eight.get("used"):
            d = sh_a["seconds_median"] - sh_b["seconds_median"]
            shell_text = (f"The shell round trip took {abs(d):.2f} s "
                          f"{'longer' if d > 0 else 'less'} with Channel v2, which reads the "
                          "reply at 8 bits; whether that is the cause was not measured. ")
        once = [label for label, b, a in channel_pairs(before, ch)[1] if b and not a]
        once_text = (
            "Uploads type at a speed they learn: each clean chunk lets the next start "
            "faster, so an upload's time depends on the uploads before it. Both runs "
            "therefore did the same two uploads in the same order, each from a fresh rig. "
            "Channel v2 changed how the screen is read, not how keys are typed "
            "(`terminal.py` is the same in both commits); on the upload path only the "
            "checksum read-back changed. The two long uploads (" + "; ".join(once)
            + ") were timed only in the first run before Channel v2, with nothing pinned "
            "and after shorter uploads had taught it to type faster: they show how long "
            "such an upload takes, not a comparison.\n\n") if once else ""
        out.append(f"""## {n}. Channels: how fast, and how often wrong

**Question.** How many bytes per second does each channel move, how many
frames per second does the pixel channel decode, how often is a transfer
wrong, and what did Channel v2 (streaming, 8-bit cells, compression)
change?

**Setup.** The server's own channel code (`PixelChannel.read_file`,
`Terminal.upload`, `RemoteShell.run`), no shortcut around it, on the
integration rig ({env['vnc_server'].split(' - ')[0]}; {env['rig']}). The
pixel window is an {env['pixel_window']}. The same harness measured the
channel before Channel v2 (commit {benv.get('commit', '-')}) and after it
(commit {env['commit']}); options the old code does not have are left out,
not faked. {ch['repeats']} attempts per configuration (10 for the shell
round trip); a transfer counts as an error if it raised or returned bytes
that differ from the file. Each bit depth uses the short render command a
channel calibrated at that depth would use. {env.get('note', '').capitalize()}.
{notes}

Reading a file from the screen (pixel channel):

{px}

Uploading a file by typing it (terminal):

{up}

{once_text}
Remote shell round trip (one `echo`, start to exit code): {shell}.

![Channel throughput before and after Channel v2](figures/channels.svg)

*Median bytes per second of each configuration on a log scale: before
Channel v2 (orange) and after it (blue); pixel reads above, terminal uploads
below. Loopback rig, so no network latency is included.*

**Reading.** At 4 bits per cell, the 300 kB PSF-style text took {t(big_b)}
before Channel v2 and {t(big_a)} after it ({x(big_b, big_a)} faster); the
20 kB netlist {t(mid_b)} and {t(mid_a)} ({x(mid_b, mid_a)} faster). {eight_text}Taking v2's parts away
one at a time on the 20 kB netlist at 4 bits: without gzip it took
{t(no_gz)}, without gzip and without streaming {t(no_gz_st)}. {shell_text}The fastest
configuration measured moved {best['bytes_per_s_median']:,.0f} bytes/s
({best['bits']} bits per cell, {best['payload']}). Typed uploads are far
slower in both, because every byte travels as keystrokes (base64, then
checked on the far side). Transfers that came back wrong: {wrong(before)}
before, {wrong(ch)} with Channel v2, whose pixel reads needed {retries} CRC
retries.

**What this does not show.** There is no network here: a real VNC link
adds a round trip per frame and per batch of keystrokes, and a slower link
lowers every number above. Only the channels the rig has are measured; SSH,
a shared filesystem and a real desktop's clipboard are not.""")
        n += 1
    comp_n = n if comp else None
    if comp:
        out.append(competitor_section(comp, n))
    else:
        out.append(f"""## {n}. Against virtuoso-bridge-lite and skillbridge

Not measured: run `benchmark/competitors/bench.py`. How each works, from its
own pages:

{competitor_table()}""")

    if tasks:
        n += 1
        out.append(task_race_section(tasks, n, comp_n))
    if mirror:
        n += 1
        out.append(mirror_section(mirror, n, comp_n))
    if tx:
        n += 1
        out.append(transactions_section(tx, n, comp_n))
    if missions:
        n += 1
        out.append(missions_section(missions, missions_before, n, n + 1 if race else None))
    race_n = None
    if race:
        n += 1
        race_n = n
        out.append(design_race_section(race, race_before, n, comp_n))
    if yrace:
        n += 1
        out.append(yield_race_section(yrace, yrace_before, n, comp_n, race_n))

    out.append("""## Reproduce

```
export SKY130_PDK=<dir>/sky130A    # see benchmark/design/sky130.py
python3 benchmark/design/sky130_compare.py 10 4
python3 benchmark/tasks/missions.py 5 4
PYTHONPATH=server/src:benchmark/design python3 benchmark/design/compare.py 10
PYTHONPATH=server/src python3 benchmark/yield/coverage.py 30
tests/integration/rig.sh start
PYTHONPATH=server/src python3 benchmark/channels/bench.py 3
tests/integration/rig.sh stop
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/competitors/bench.py --vbl <dir> --skillbridge <dir> --key <key>
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/race.py --vbl <dir> --skillbridge <dir> --key <key>
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/mirror.py --vbl <dir> --skillbridge <dir> --key <key>
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/transactions.py --vbl <dir> --skillbridge <dir> --key <key>
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/design_race.py --vbl <dir> --skillbridge <dir> --key <key>
python3 benchmark/yield/sky130_offset.py 0,1,2,3
taskset -c 0,1 /opt/bench/venv/bin/python benchmark/tasks/yield_race.py --vbl <dir> --skillbridge <dir> --key <key>
python3 benchmark/summarise.py
```
""")
    return "\n\n".join(out)


# ----------------------------------------------------------------- website
REPO = "https://github.com/chennakeshavadasa/bifrost-mcp"


def web_page(report_text: str) -> str:
    """The website's benchmark page: the report, with its figures inline.

    Same numbers, same words: the page is a transform of REPORT.md, so the
    two cannot disagree."""
    body = report_text.split("\n", 1)[1]            # drop the report's own title
    first, rest = body.lstrip("\n").split("\n\n", 1)
    # The pixel-channel section stays in REPORT.md (owner, 2026-12-05: the
    # pixel channel is too slow to be worth comparing); the comparison with
    # the other tools and the task race are on the site (the race since the
    # owner asked, 2026-12-06).
    rest = re.sub(r"^## \d+\. Channels[^\n]*\n.*?(?=^## )", "", rest, flags=re.M | re.S)
    rest = "\n".join(line for line in rest.split("\n")
                     if not line.startswith(("| Channels", "tests/integration/rig.sh",
                                             "PYTHONPATH=server/src python3 benchmark/channels")))
    # The sections are numbered again so the page has no gap, and the text's
    # references to them with them.
    new = {int(n): i for i, n in enumerate(re.findall(r"^## (\d+)\. ", rest, flags=re.M), 1)}

    def section(m):
        if int(m.group(2)) not in new:
            raise SystemExit(f"the site page names {m.group(0)}, which is only in REPORT.md")
        return f"{m.group(1)}ection {new[int(m.group(2))]}"
    rest = re.sub(r"\b([Ss])ection (\d+)\b", section, rest)
    rest = re.sub(r"^## (\d+)\. ", lambda m: f"## {new[int(m.group(1))]}. ", rest, flags=re.M)

    def figure(m):
        svg = (FIGURES / m.group(2)).read_text().strip()
        caption = " ".join(m.group(3).split())
        return (f'<figure class="bf-fig"><div class="bf-fig__card">{svg}</div>'
                f"<figcaption>{html.escape(caption, quote=False)}</figcaption></figure>\n")
    rest = re.sub(r"!\[([^\]]*)\]\(figures/([\w.-]+\.svg)\)\n\n\*([^*]+)\*\n", figure, rest)
    rest = re.sub(r"(### Every measurement\n\n)(.*?)(\n### )",
                  lambda m: (m.group(1) + "<details><summary>Every path of every tool, with "
                             "ranges</summary>\n\n" + m.group(2).strip() + "\n\n</details>\n"
                             + m.group(3)), rest, flags=re.S)
    # The race's full table too: the figure and the reading carry it.
    # It is followed by text, not a heading, so it takes a paragraph's margin.
    rest, n = re.subn(r"^(\| Task \| Tool \| Way \|.*?\n)(?=\n)",
                      lambda m: ('<details style="margin: 0 0 1rem"><summary>Every task, tool '
                                 "and way, loopback and 20 ms</summary>\n\n" + m.group(1)
                                 + "\n</details>\n"),
                      rest, count=1, flags=re.M | re.S)
    if "The task race" in rest and not n:
        raise SystemExit("the task race's table was not found for the site page")
    # The mirror's two tables too: the figure carries the 20 ms numbers.
    rest, n = re.subn(r"^(\| Tool \| Way \| Reads: .*?\n)(?=\n\*\*)",
                      lambda m: ('<details style="margin: 0 0 1rem"><summary>Every way of '
                                 "reading the cell and the instance, loopback and 20 ms, and "
                                 "one read by how it was answered</summary>\n\n" + m.group(1)
                                 + "\n</details>\n"),
                      rest, count=1, flags=re.M | re.S)
    if "The schematic mirror" in rest and not n:
        raise SystemExit("the mirror's tables were not found for the site page")
    # The transactions' table too: the figure carries the 50 changes at 20 ms.
    rest, n = re.subn(r"^(\| Changes \| Tool \| Way \|.*?\n)(?=\n\*\*)",
                      lambda m: ('<details style="margin: 0 0 1rem"><summary>Every plan size, '
                                 "tool and way, loopback and 20 ms</summary>\n\n" + m.group(1)
                                 + "\n</details>\n"),
                      rest, count=1, flags=re.M | re.S)
    if "One-trip transactions" in rest and not n:
        raise SystemExit("the transactions' table was not found for the site page")
    # The missions' table too: the figure carries the medians.
    rest, n = re.subn(r"^(\| Seed \| Schedule \|.*?\n)(?=\n\*\*)",
                      lambda m: ('<details style="margin: 0 0 1rem"><summary>Every seed, '
                                 "under each look schedule</summary>\n\n" + m.group(1)
                                 + "\n</details>\n"),
                      rest, count=1, flags=re.M | re.S)
    if "Missions: a sizing job" in rest and not n:
        raise SystemExit("the missions' table was not found for the site page")
    # The sizing race's table too: the figure carries the 20 ms medians.
    rest, n = re.subn(r"^(\| Round trip \| Tool \| Way \| Right \|.*?\n)(?=\n\*\*)",
                      lambda m: ('<details style="margin: 0 0 1rem"><summary>Every tool and '
                                 "way, loopback and 20 ms</summary>\n\n" + m.group(1)
                                 + "\n</details>\n"),
                      rest, count=1, flags=re.M | re.S)
    if "The task race, sizing" in rest and not n:
        raise SystemExit("the sizing race's table was not found for the site page")
    # The yield race's two tables too: the figures carry the 20 ms medians
    # and every estimate against its reference.
    for head, summary in ((r"\| Round trip \| Tool \| Way \| Right \| Time to the estimates",
                           "Every tool and way, loopback and 20 ms"),
                          (r"\| Corner \| Systematic offset",
                           "The reference at each corner, and its check against plain Monte "
                           "Carlo")):
        rest, n = re.subn(rf"^({head} \|.*?\n)(?=\n)",
                          lambda m, summary=summary: (
                              f'<details style="margin: 0 0 1rem"><summary>{summary}'
                              "</summary>\n\n" + m.group(1) + "\n</details>\n"),
                          rest, count=1, flags=re.M | re.S)
        if "The task race, yield" in rest and not n:
            raise SystemExit("the yield race's tables were not found for the site page")
    rest = re.sub(r"^\[(\d)\] (https://\S+?)(  )?$", r"[\1] [\2](\2)\3", rest, flags=re.M)
    rest = rest.replace("`ROADMAP.md`", f"[`ROADMAP.md`]({REPO}/blob/main/ROADMAP.md)")
    rest = rest.replace("## Reproduce\n", f"## Reproduce\n\nThe harness, the result files and "
                        f"this report as markdown are in the repository's "
                        f"[benchmark directory]({REPO}/tree/main/benchmark).\n")
    lead = ("What Bifrost has been measured to do, how, and what each measurement does not "
            "show. Every number on this page is generated from the result files in the "
            "repository; none is typed by hand, and nothing is claimed that was not run. "
            "Nothing here was run on Virtuoso: the table says what each part is.")
    return f"""---
layout: ../../layouts/BifrostLayout.astro
title: "Benchmark - Bifrost"
description: "Measured, not claimed: the optimisers and missions on SKY130 circuits with ngspice, sizing on formulas with a known optimum, high-sigma yield against exact answers, and Bifrost against virtuoso-bridge-lite and skillbridge, call by call and on whole tasks."
sidebar: true
sidebarTitle: "Benchmark"
---

# Benchmark

<p class="bf-lead">{lead}</p>

{rest}"""


def _load(name: str) -> dict | None:
    path = RESULTS / name
    return json.loads(path.read_text()) if path.exists() else None


def main() -> None:
    FIGURES.mkdir(exist_ok=True)
    opt = json.loads((RESULTS / "optimisers.json").read_text())
    hs = json.loads((RESULTS / "highsigma.json").read_text())
    sky, ch = _load("design_sky130.json"), _load("channels.json")
    before = _load("channels_before_v2.json")
    comp = _load("competitors.json")
    tasks = _load("tasks.json")
    mirror = _load("mirror.json")
    tx = _load("transactions.json")
    missions, missions_before = _load("missions.json"), _load("missions_before_poll.json")
    race, race_before = _load("design_race.json"), _load("design_race_before_fixes.json")
    yrace, yrace_before = _load("yield_race.json"), _load("yield_race_before_fix.json")
    write_csv(RESULTS / "optimisers.csv", optimiser_rows(opt))
    write_csv(RESULTS / "highsigma.csv", highsigma_table(hs)[1])
    optimiser_figure(opt, FIGURES / "optimisers.svg")
    highsigma_figure(hs, FIGURES / "highsigma.svg")
    if sky and sky.get("complete"):
        write_csv(RESULTS / "design_sky130.csv", sky130_rows(sky))
        optimiser_figure(sky, FIGURES / "design_sky130.svg",
                         xlabel="ngspice simulations", ylabel="gap to the reference (%)")
    if ch and ch.get("complete"):
        write_csv(RESULTS / "channels.csv", channel_rows(before, ch))
        channel_figure(before, ch, FIGURES / "channels.svg")
    if comp:
        write_csv(RESULTS / "competitors.csv", competitor_rows(comp))
        winners_figure(comp, FIGURES / "competitors_winners.svg")
        for rtt, name in ((0, "loopback"), (max(c["rtt_ms"] for c in comp["conditions"]),
                                             "network")):
            speed_figure(comp, rtt, FIGURES / f"competitors_{name}.svg")
            speed_figure(comp, rtt, FIGURES / f"competitors_skill_{name}.svg", SKILL_OPS)
    if tasks:
        write_csv(RESULTS / "tasks.csv", task_rows(tasks))
        task_race_figure(tasks, FIGURES / "tasks_network.svg")
    if mirror:
        write_csv(RESULTS / "mirror.csv", mirror_rows(mirror))
        mirror_figure(mirror, FIGURES / "mirror.svg")
    if tx:
        write_csv(RESULTS / "transactions.csv", transactions_rows(tx))
        transactions_figure(tx, FIGURES / "transactions.svg")
    if missions:
        write_csv(RESULTS / "missions.csv", missions_rows(missions, missions_before))
        missions_figure(missions, missions_before, FIGURES / "missions.svg")
    if race:
        write_csv(RESULTS / "design_race.csv", design_race_rows(race))
        design_race_figure(race, FIGURES / "design_race.svg")
    if yrace:
        write_csv(RESULTS / "yield_race.csv", yield_race_rows(yrace))
        yield_race_figure(yrace, FIGURES / "yield_race.svg")
        yield_estimates_figure(yrace, FIGURES / "yield_race_estimates.svg")
    text = report(opt, hs, sky, before, ch, comp, tasks, mirror, tx, missions, missions_before,
                  race, race_before, yrace, yrace_before)
    (HERE / "REPORT.md").write_text(text)
    print("wrote REPORT.md, results/*.csv, figures/*.svg")
    if len(sys.argv) == 3 and sys.argv[1] == "--web":
        Path(sys.argv[2]).write_text(web_page(text))
        print(f"wrote {sys.argv[2]}")


if __name__ == "__main__":
    main()
