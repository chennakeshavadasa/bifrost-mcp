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
#: What each tool says about itself, from its own pages (read 2026-12-05).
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
     "on 127.0.0.1 [1, 2]",
     "an IPC server loaded into Virtuoso; the Python client talks to it over a "
     "socket [3, 4]"),
    ("Needs software run on the Virtuoso host beyond the desktop",
     "no: its helpers are typed in through the keyboard",
     "yes: a daemon loaded from the CIW, reached over SSH [1, 2]",
     "yes: an IPC server loaded into Virtuoso and a Python client that can reach "
     "its socket [3, 4]"),
    ("Simulation and sizing it ships",
     "OCEAN runs, Maestro read and run, corners, Monte Carlo, pattern-search "
     "optimiser, Bayesian sizing, high-sigma yield",
     "Maestro, standalone Spectre with PSF parsing, an optimizer workflow [1, 2]",
     "none stated; it runs SKILL functions from Python [3, 4]"),
    ("Speed where SSH is open", "measured in this section: commands, files",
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
#: the end has every path.
DEFAULT_PATHS = {("Bifrost", "paramiko"), ("virtuoso-bridge-lite", "OpenSSH, ControlMaster"),
                 ("virtuoso-bridge-lite", "its tunnel and daemon"),
                 ("skillbridge", "Unix socket (its default), through ssh -N -L")}
SHORT_PATHS = {"OpenSSH, ControlMaster": "OpenSSH, ControlMaster",
               "its tunnel and daemon": "its tunnel and daemon",
               "Unix socket (its default), through ssh -N -L": "Unix socket, its default",
               "TCP, through ssh -N -L": "TCP"}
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
           "upload_100kB": "uploading a 100 kB file"}
NOT_OFFERED = {"Bifrost": "not over SSH: types SKILL into the CIW",
               "skillbridge": "not offered: SKILL only"}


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
        parts = r.get("parts", {})
        opened = parts.get("open_ms")
        rows.append({"rtt_ms": r["rtt_ms"], "op": r["op"], "operation": comp["ops"][r["op"]],
                     "tool": r["tool"], "path": r["how"], "n": r["n"],
                     "median_ms": r["median_ms"], "min_ms": r["min_ms"], "max_ms": r["max_ms"],
                     "errors": r["errors"], "verify_ms": parts.get("verify_ms", ""),
                     "transfer_ms": parts.get("transfer_ms", ""),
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
            cells.append(f"{med} ({_ms(r['min_ms'])} to {_ms(r['max_ms'])})")
        verified = any((_comp_row(comp, rtt, op, tool, how) or {}).get("parts", {}).get("verify_ms")
                       for rtt in rtts)
        path = SHORT_PATHS.get(how, how) + (", verified †" if verified else "")
        name = comp["ops"][op] if op != last_op else ""
        last_op = op
        lines.append("| " + " | ".join([name, tool, path] + cells + [str(n), str(errors)]) + " |")
    return "\n".join(lines)


def _default_row(comp: dict, rtt: int, op: str, tool: str) -> dict | None:
    return next((r for r in comp["rows"] if r["rtt_ms"] == rtt and r["op"] == op
                 and r["tool"] == tool and (tool, r["how"]) in DEFAULT_PATHS), None)


def race(comp: dict, rtt: int, op: str) -> dict:
    """One task under one condition: each tool's default time, the winner, its margin."""
    times = {t: (_default_row(comp, rtt, op, t) or {}).get("median_ms") for t in TOOLS}
    ran = sorted((v, t) for t, v in times.items() if v is not None)
    winner = ran[0][1]
    margin = ran[1][0] / ran[0][0] if len(ran) > 1 else None
    return {"times": times, "winner": winner, "margin": margin,
            "checked": {t for t in TOOLS
                        if (_default_row(comp, rtt, op, t) or {}).get("parts", {}).get("verify_ms")}}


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


def _rounded_bar(x1: float, y0: float, length: float, h: float = 14, rr: float = 4) -> str:
    """A bar square at the baseline with a 4 px rounded data end."""
    x2 = x1 + length
    rr = min(rr, length / 2)
    return (f"M{x1:.1f},{y0:.1f} H{x2 - rr:.1f} Q{x2:.1f},{y0:.1f} {x2:.1f},{y0 + rr:.1f} "
            f"V{y0 + h - rr:.1f} Q{x2:.1f},{y0 + h:.1f} {x2 - rr:.1f},{y0 + h:.1f} H{x1:.1f} Z")


#: The tools that race: the ones that run commands and move files over SSH.
#: skillbridge carries SKILL only, and Bifrost does not send SKILL over SSH,
#: so SKILL calls are not compared.
RACERS = ("Bifrost", "virtuoso-bridge-lite")

#: The pictures are drawn at the width of the website's text column, so
#: they show at full size there and their 13 px text stays 13 px.
FIG_W = 700


def winners_figure(comp: dict, path: Path) -> None:
    """The verdict in one picture: the fastest tool for each task, both conditions."""
    rtts = [c["rtt_ms"] for c in comp["conditions"]]
    left, colw, rowh = 16, 206, 38
    cx = [272, 486]
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            "Bifrost against virtuoso-bridge-lite over SSH: who is faster</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>Commands and files, each tool on its default "
            "path, by median time.</text>",
            f"<text x='{left}' y='70' fill='{INK_2}'>The number: how many times faster the winner "
            "was.</text>"]
    y = 104
    heads = [("On one machine", "loopback") if r == 0 else ("Over a network", f"{r} ms round trip")
             for r in rtts]
    for k, (h1, h2) in enumerate(heads):
        body.append(f"<text x='{cx[k]}' y='{y}' font-weight='bold' fill='{INK}'>{h1}</text>")
        body.append(f"<text x='{cx[k]}' y='{y + 17}' fill='{INK_2}'>{h2}</text>")
    y += 17
    desc = []
    for ops in (FILE_OPS,):
        y += 22
        for op in ops:
            body.append(f"<line x1='{left}' x2='{FIG_W - 14}' y1='{y}' y2='{y}' stroke='{HAIR}'/>")
            cy = y + rowh / 2
            checked = any(race(comp, rtt, op)["checked"] for rtt in rtts)
            body.append(f"<text x='{left}' y='{cy + 4.5:.1f}' fill='{INK}'>{_esc(TASKS[op])}"
                        + (" †" if checked else "") + "</text>")
            for k, rtt in enumerate(rtts):
                r = race(comp, rtt, op)
                t = r["winner"]
                col = TOOL_COLOURS[t]
                tip = "; ".join(f"{name}: {_ms(v)} ms" for name, v in r["times"].items()
                                if v is not None)
                margin = _x(r["margin"]) if r["margin"] else "only one"
                body.append(f"<g><title>{_esc(TASKS[op])}, {heads[k][0].lower()} "
                            f"({heads[k][1]}): {t} faster, by {margin}. {_esc(tip)}</title>")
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
    _legend(body, left, y, RACERS)
    y += 26
    body.append(f"<text x='{left}' y='{y}' fill='{INK_2}'>† Bifrost reads every upload back "
                "and checks its hash, which takes time;</text>")
    y += 18
    body.append(f"<text x='{left + 9}' y='{y}' fill='{INK_2}'>virtuoso-bridge-lite does not check "
                "what arrived.</text>")
    H = y + 16
    out = _svg(FIG_W, H, "fig-winners",
               "Bifrost against virtuoso-bridge-lite over SSH: who is faster",
               "Four tasks against two conditions; each cell names the faster tool, in its "
               "colour, and how many times faster it was. " + ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def speed_figure(comp: dict, rtt: int, path: Path) -> None:
    """How long each task took under one condition: a panel per task, a bar per tool."""
    left, label_r, base, bar_max = 16, 146, 154, 300
    title = (f"Over a network ({rtt} ms round trip): how long each task took" if rtt else
             "On one machine (loopback): how long each task took")
    body = [f"<text x='{left}' y='30' font-size='17' font-weight='bold' fill='{INK}'>"
            f"{_esc(title)}</text>",
            f"<text x='{left}' y='52' fill='{INK_2}'>Median of the attempts, each tool on its "
            "default path. Shorter is faster.</text>",
            f"<text x='{left}' y='70' fill='{INK_2}'>Each task has its own scale.</text>"]
    y = 84
    desc = []
    for ops in (FILE_OPS,):
        for op in ops:
            r = race(comp, rtt, op)
            tools = [t for t in TOOLS if r["times"][t] is not None]
            y += 22
            body.append(f"<text x='{left}' y='{y}' font-weight='bold' fill='{INK}'>"
                        f"{_esc(TASKS[op])}</text>")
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
                checked = " †" if tool in r["checked"] else ""
                verdict = ("fastest" if tool == r["winner"] else
                           f"{_x(v / r['times'][r['winner']])} slower")
                tip = f"{tool}, {_esc(TASKS[op][0].lower() + TASKS[op][1:])}: {_ms(v)} ms, {verdict}"
                parts = (_default_row(comp, rtt, op, tool) or {}).get("parts", {})
                if checked and parts.get("transfer_ms") and parts.get("verify_ms"):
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
                weight = " font-weight='bold'" if tool == r["winner"] else ""
                tag = INK if tool == r["winner"] else INK_2
                body.append(f"<text x='{x2 + 8:.1f}' y='{cy + 4.5:.1f}' fill='{INK}'>"
                            f"{_ms(v)} ms{checked} <tspan fill='{tag}'{weight}>{verdict}</tspan></text>")
                desc.append(f"{TASKS[op]}, {tool}: {_ms(v)} ms, {verdict}")
            y += 8 + 24 * len(tools)
    y += 34
    _legend(body, left, y, RACERS)
    y += 26
    body.append(f"<text x='{left}' y='{y}' fill='{INK_2}'>† Bifrost reads every upload back "
                "and checks its hash; virtuoso-bridge-lite</text>")
    y += 18
    body.append(f"<text x='{left + 9}' y='{y}' fill='{INK_2}'>does not. Its bar shows the transfer "
                "(solid) and the check (light).</text>")
    H = y + 16
    out = _svg(FIG_W, H, f"fig-speed-{rtt}", title, ". ".join(desc) + ".")
    path.write_text("\n".join(out + body + ["</svg>"]) + "\n")


def capability_table() -> str:
    rows = [
        ("Run commands on the server", "yes", "yes [1, 2]", "no [3, 4]"),
        ("Move files", "yes, and checks each upload arrived", "yes [1, 2]", "no [3, 4]"),
        ("Call SKILL", "yes, typed into the CIW, never over SSH",
         "yes, through a daemon over an SSH tunnel [1, 2]",
         "yes, through an IPC server over a socket [3, 4]"),
        ("Works with nothing but a VNC desktop", "yes", "no: needs SSH [1, 2]",
         "no: needs a socket the client can reach [3, 4]"),
        ("Runs a server inside Virtuoso", "no: nothing of its own listens",
         "yes, a daemon loaded from the CIW, on 127.0.0.1 [1, 2]",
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


def competitor_section(comp: dict, n: int) -> str:
    env, tools = comp["environment"], comp["tools"]
    rtts = [c["rtt_ms"] for c in comp["conditions"]]
    far = max(rtts)
    raced = [r for r in comp["rows"] if r["op"] in FILE_OPS and r["tool"] in RACERS]
    total = sum(r["n"] for r in raced)
    wrong = sum(r["errors"] for r in raced)
    commits = ", ".join(f"{t} {tools[t]['commit'][:7]}" for t in RACERS)
    up = _default_row(comp, far, "upload_100kB", "Bifrost")["parts"]
    vbl_up = race(comp, far, "upload_100kB")["times"]["virtuoso-bridge-lite"]

    def said(names):
        names = list(dict.fromkeys(names))
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]

    net = {op: race(comp, far, op)["winner"] for op in FILE_OPS}
    loop = {op: race(comp, 0, op)["winner"] for op in FILE_OPS}
    b_net = [PHRASES[op] for op in FILE_OPS if net[op] == "Bifrost"]
    v_net = [PHRASES[op] for op in FILE_OPS if net[op] != "Bifrost"]
    answer = f"**In short.** Over a network, Bifrost was faster at {said(b_net)}"
    if v_net:
        answer += f"; virtuoso-bridge-lite at {said(v_net)}"
        if net["upload_100kB"] != "Bifrost" and up["transfer_ms"] < vbl_up:
            answer += (f". Bifrost's upload transfer alone ({_ms(up['transfer_ms'])} ms) was "
                       f"quicker than virtuoso-bridge-lite's whole upload ({_ms(vbl_up)} ms); "
                       "Bifrost then reads the file back to check it arrived intact, and "
                       "virtuoso-bridge-lite does not")
    answer += "."
    flips = [op for op in FILE_OPS if loop[op] != net[op]]
    if flips:
        answer += (" On one machine, where the network costs nothing, " + said(
            [f"{loop[op]} was faster at {PHRASES[op]}" for op in flips]) + ".")
    return f"""## {n}. Against virtuoso-bridge-lite over SSH: commands and files

Where a site allows SSH, Bifrost runs commands and moves files over it. So
does virtuoso-bridge-lite, so the two are compared here, each through its own
published code, unmodified, on one SSH server: on one machine (loopback) and
over a network with a {far} ms round trip.

SKILL calls are not compared. Bifrost does not send SKILL over SSH: it types
SKILL into the CIW, so that nothing of its own listens on the design server.
skillbridge carries SKILL only, so it has no commands or files to compare. A
faster SKILL path where a site allows SSH is future work.

{answer}

![Bifrost against virtuoso-bridge-lite over SSH: who is faster](figures/competitors_winners.svg)

*Who was faster at each task, on one machine and over a network, and by how
many times. Hover a cell for both tools' times.*

![Over a network: how long each task took](figures/competitors_network.svg)

*Over a network ({far} ms round trip): a panel per task, shorter is faster.
The faster bar is marked; the other says how many times slower it was.
Bifrost's upload bar shows the transfer (solid) and the check (light).*

![On one machine: how long each task took](figures/competitors_loopback.svg)

*The same tasks on one machine (loopback), where the network costs nothing
and each tool's own overhead shows.*

### What each tool can do

{capability_table()}

### How it was measured

- **Same server, same conditions.** {commits}, each through its own code,
  against one OpenSSH server, the same account and key. The {far} ms round
  trip came from `delay.py`, a proxy in front of the SSH server ({far // 2} ms
  each way), and both tools' traffic went through it. It adds latency only,
  not limited bandwidth or loss.
- **Every answer checked.** Command output and the SHA-256 of every file
  moved: {wrong} wrong in {total:,} timed operations. The pictures show
  medians of 10 or 30 attempts.
- **Bifrost's upload checks what arrived.** It reads the file back and
  compares its hash; virtuoso-bridge-lite does not. Over the network that is
  {_ms(up['transfer_ms'])} ms of transfer and {_ms(up['verify_ms'])} ms of checking.
- **Default paths.** The pictures use each tool's default way of working:
  Bifrost's paramiko connection, virtuoso-bridge-lite's OpenSSH with
  ControlMaster. The other ways (Bifrost's fallback to the `ssh` binary
  without paramiko, virtuoso-bridge-lite's paramiko backend) are in the table
  below.
- **The machine.** {env['machine']}. Python {env['python']},
  paramiko {env['paramiko']}, {env['openssh'].split(',')[0]}.

### Found while measuring

- Bifrost's own checked upload was slow and is fixed: unpipelined SFTP
  writes, a new SFTP channel per call, and a remote checksum that stalled
  the next write. A file under a megabyte is now read back over the same
  channel and hashed here.
- virtuoso-bridge-lite's paramiko backend refuses
  `StrictHostKeyChecking yes`, because OpenSSH 9.6 reports that setting as
  `true`. The harness leaves the option at its default.

### Every measurement

Every path of both tools: median, with the fastest and slowest attempt, in
milliseconds; the faster median of each task in bold.

{competitor_measured_table(comp, FILE_OPS, RACERS)}

\u2020 Checked: Bifrost reads the file back and compares its hash.

The harness also timed SKILL calls through virtuoso-bridge-lite and
skillbridge; they are in `benchmark/results/competitors.json` and not
compared here.

### How to run it again

The SSH server, as set up for this run:

```
apt-get install -y openssh-server openssh-client
useradd -m eda
ssh-keygen -t ed25519 -N "" -f /root/.ssh/bench_key
install -d -m700 -o eda -g eda /home/eda/.ssh
install -m600 -o eda -g eda /root/.ssh/bench_key.pub /home/eda/.ssh/authorized_keys
ssh-keygen -A && mkdir -p /run/sshd
/usr/sbin/sshd -p 2222 -o ListenAddress=127.0.0.1 -o PasswordAuthentication=no \\
    -o PermitRootLogin=no -o AllowUsers=eda
mkdir -p /opt/bench && cd /opt/bench
git clone https://github.com/Arcadia-1/virtuoso-bridge-lite && git -C virtuoso-bridge-lite checkout {tools['virtuoso-bridge-lite']['commit'][:7]}
git clone https://github.com/unihd-cag/skillbridge && git -C skillbridge checkout {tools['skillbridge']['commit'][:7]}
python3 -m venv venv && venv/bin/pip install -e ./skillbridge -e ./virtuoso-bridge-lite -e <bifrost>/server paramiko
```

Then, from the repository, on an otherwise idle machine (about 11 minutes):

```
/opt/bench/venv/bin/python benchmark/competitors/bench.py \\
    --vbl /opt/bench/virtuoso-bridge-lite --skillbridge /opt/bench/skillbridge \\
    --key /root/.ssh/bench_key
```"""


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
           ch: dict | None, comp: dict | None = None) -> str:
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
        ("| Against virtuoso-bridge-lite over SSH: commands and files | "
         + ("measured, loopback and a 20 ms round trip | each tool's own code over one SSH "
            "server. SKILL calls are not compared: Bifrost does not send SKILL over SSH |"
            if comp else "not measured | how each works is cited from its own pages |")),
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
    if comp:
        out.append(competitor_section(comp, n))
    else:
        out.append(f"""## {n}. Against virtuoso-bridge-lite and skillbridge

Not measured: run `benchmark/competitors/bench.py`. How each works, from its
own pages:

{competitor_table()}""")

    out.append("""## Reproduce

```
export SKY130_PDK=<dir>/sky130A    # see benchmark/design/sky130.py
python3 benchmark/design/sky130_compare.py 10 4
PYTHONPATH=server/src:benchmark/design python3 benchmark/design/compare.py 10
PYTHONPATH=server/src python3 benchmark/yield/coverage.py 30
tests/integration/rig.sh start
PYTHONPATH=server/src python3 benchmark/channels/bench.py 3
tests/integration/rig.sh stop
/opt/bench/venv/bin/python benchmark/competitors/bench.py --vbl <dir> --skillbridge <dir> --key <key>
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
    # the other tools over SSH is on the site. The sections are numbered again
    # so the page has no gap.
    rest = re.sub(r"^## \d+\. Channels[^\n]*\n.*?(?=^## )", "", rest, flags=re.M | re.S)
    rest = "\n".join(line for line in rest.split("\n")
                     if not line.startswith(("| Channels", "tests/integration/rig.sh",
                                             "PYTHONPATH=server/src python3 benchmark/channels")))
    counter = iter(range(1, 100))
    rest = re.sub(r"^## \d+\. ", lambda m: f"## {next(counter)}. ", rest, flags=re.M)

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
    rest = re.sub(r"^\[(\d)\] (https://\S+?)(  )?$", r"[\1] [\2](\2)\3", rest, flags=re.M)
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
description: "Measured, not claimed: the optimisers on SKY130 circuits with ngspice, sizing on formulas with a known optimum, high-sigma yield against exact answers, and Bifrost against virtuoso-bridge-lite over SSH."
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
    text = report(opt, hs, sky, before, ch, comp)
    (HERE / "REPORT.md").write_text(text)
    print("wrote REPORT.md, results/*.csv, figures/*.svg")
    if len(sys.argv) == 3 and sys.argv[1] == "--web":
        Path(sys.argv[2]).write_text(web_page(text))
        print(f"wrote {sys.argv[2]}")


if __name__ == "__main__":
    main()
