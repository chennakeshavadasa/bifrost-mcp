"""PVT corners and Monte Carlo: what the block-in-context tier reports.

A block that meets its spec at the typical corner has been shown to work once.
The question the in-context tier answers is whether it works everywhere it
will be asked to: every process corner, supply and temperature the chip will
see, and the spread of device mismatch. Two summaries do that.

``summarise_corners`` takes one row per PVT corner and reports, for each spec
metric, the worst value, where it occurred and its margin, and every corner
that fails. A corner that did not complete is never counted as passing.

``summarise_monte_carlo`` takes one row per Monte Carlo iteration and reports
the distribution of each metric, its distance from each limit in sigmas, and
the yield. The yield comes with an exact (Clopper-Pearson) lower bound,
because "200 out of 200 passed" is a statement about 200 samples, not a
promise of 100 % -- it supports about 98.5 % at 95 % confidence, and saying
so is the difference between evidence and a verdict.
"""

from __future__ import annotations

import math

from .ocean import SimTable


def vet_spec(spec: dict) -> None:
    """Each metric needs a numeric min, max or both."""
    for metric, limits in spec.items():
        if not isinstance(limits, dict) or not ({"min", "max"} & set(limits)):
            raise ValueError(f"{metric}: give a limit as {{\"min\": x}}, "
                             "{\"max\": y} or both")
        for key in ("min", "max"):
            value = limits.get(key)
            if value is not None and (isinstance(value, bool)
                                      or not isinstance(value, (int, float))):
                raise ValueError(f"{metric}: {key} must be a number")


def _margin(value: float, limits: dict) -> float:
    """Distance inside the limits; negative when outside."""
    low, high = limits.get("min"), limits.get("max")
    margins = []
    if low is not None:
        margins.append(value - low)
    if high is not None:
        margins.append(high - value)
    return min(margins) if margins else math.inf


def _limit_text(limits: dict) -> str:
    low, high = limits.get("min"), limits.get("max")
    if low is not None and high is not None:
        return f"{low} .. {high}"
    return f">= {low}" if low is not None else f"<= {high}"


def summarise_corners(table: SimTable, spec: dict) -> dict:
    """Worst case per metric across PVT corners."""
    vet_spec(spec)
    ok_rows = [r for r in table.rows if r.ok]
    errors = [r.run for r in table.rows if not r.ok]
    metrics = {}
    failing_runs: set[str] = set()
    for metric, limits in spec.items():
        have = [(r, r.metrics.get(metric)) for r in ok_rows]
        values = [(r, v) for r, v in have if v is not None]
        missing = [r.run for r, v in have if v is None]
        if not values:
            metrics[metric] = {"status": "missing", "limit": _limit_text(limits),
                               "missing_runs": missing}
            continue
        worst_row, worst = min(values, key=lambda rv: _margin(rv[1], limits))
        failing = [r.run for r, v in values if _margin(v, limits) < 0]
        failing_runs.update(failing)
        entry = {
            "status": "fail" if failing else ("incomplete" if missing else "pass"),
            "limit": _limit_text(limits),
            "worst": worst,
            "worst_run": worst_row.run,
            "worst_corner": worst_row.extra,
            "margin": _margin(worst, limits),
            "range": [min(v for _, v in values), max(v for _, v in values)],
            "failing_runs": failing,
        }
        if missing:
            entry["missing_runs"] = missing
        metrics[metric] = entry

    statuses = [m["status"] for m in metrics.values()]
    passed = (bool(ok_rows) and not errors and table.complete
              and all(s == "pass" for s in statuses))
    if passed:
        headline = f"every spec met in all {len(ok_rows)} corners"
    elif failing_runs:
        headline = (f"{len(failing_runs)} of {len(table.rows)} corners fail the "
                    "spec; see each metric's worst corner")
    elif errors or not table.complete:
        headline = ("no corner fails, but not every corner completed; this is "
                    "not a pass")
    else:
        headline = "some spec metrics were not measured in every corner"
    return {
        "pass": passed,
        "headline": headline,
        "corners": len(table.rows),
        "completed": len(ok_rows),
        "did_not_complete": errors,
        "metrics": metrics,
        "problems": table.problems,
    }


# -- Monte Carlo ----------------------------------------------------------------
def _log_binom_pmf(k: int, n: int, p: float) -> float:
    if p <= 0:
        return 0.0 if k == 0 else -math.inf
    if p >= 1:
        return 0.0 if k == n else -math.inf
    return (math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
            + k * math.log(p) + (n - k) * math.log1p(-p))


def _upper_tail(k: int, n: int, p: float) -> float:
    """P(X >= k) for X ~ Binomial(n, p)."""
    return min(1.0, sum(math.exp(_log_binom_pmf(i, n, p)) for i in range(k, n + 1)))


def yield_lower_bound(passed: int, total: int, confidence: float = 0.95) -> float:
    """One-sided Clopper-Pearson lower bound on the pass probability."""
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    if total <= 0 or passed <= 0:
        return 0.0
    alpha = 1 - confidence
    if passed == total:
        return alpha ** (1 / total)
    lo, hi = 0.0, passed / total
    for _ in range(80):
        mid = (lo + hi) / 2
        if _upper_tail(passed, total, mid) < alpha:
            lo = mid
        else:
            hi = mid
    return lo


def _stats(values: list[float]) -> dict:
    n = len(values)
    mean = sum(values) / n
    std = math.sqrt(sum((v - mean) ** 2 for v in values) / (n - 1)) if n > 1 else 0.0
    return {"n": n, "mean": mean, "std": std, "min": min(values),
            "max": max(values), "mean_minus_3sigma": mean - 3 * std,
            "mean_plus_3sigma": mean + 3 * std}


def summarise_monte_carlo(table: SimTable, spec: dict,
                          confidence: float = 0.95) -> dict:
    """Distribution, sigma to each limit, and yield with a lower bound."""
    vet_spec(spec)
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    ok_rows = [r for r in table.rows if r.ok]
    failed = [r.run for r in table.rows if not r.ok]
    warnings = list(table.problems)
    if failed:
        warnings.append(
            f"{len(failed)} iteration(s) produced no values and are excluded. "
            "If they failed because the circuit failed, the yield below is "
            "optimistic; find out why before quoting it")
    metrics = {}
    names = list(spec) or sorted({k for r in ok_rows for k in r.metrics})
    for metric in names:
        values = [r.metrics[metric] for r in ok_rows
                  if r.metrics.get(metric) is not None]
        if not values:
            metrics[metric] = {"status": "missing"}
            continue
        entry = _stats(values)
        limits = spec.get(metric)
        if limits:
            passes = sum(1 for v in values if _margin(v, limits) >= 0)
            entry["limit"] = _limit_text(limits)
            entry["pass"] = passes
            entry["fail"] = len(values) - passes
            entry["yield"] = passes / len(values)
            entry["yield_lower_bound"] = yield_lower_bound(passes, len(values),
                                                           confidence)
            if entry["std"] > 0:
                sig = []
                if limits.get("min") is not None:
                    sig.append((entry["mean"] - limits["min"]) / entry["std"])
                if limits.get("max") is not None:
                    sig.append((limits["max"] - entry["mean"]) / entry["std"])
                entry["sigma_to_limit"] = min(sig)
            missing = len(ok_rows) - len(values)
            if missing:
                entry["missing_values"] = missing
        metrics[metric] = entry

    joint = None
    if spec and ok_rows:
        judged = [r for r in ok_rows
                  if all(r.metrics.get(m) is not None for m in spec)]
        passes = sum(1 for r in judged
                     if all(_margin(r.metrics[m], lim) >= 0 for m, lim in spec.items()))
        if judged:
            joint = {"iterations": len(judged), "pass": passes,
                     "yield": passes / len(judged),
                     "yield_lower_bound": yield_lower_bound(passes, len(judged),
                                                            confidence),
                     "confidence": confidence}
    if len(ok_rows) < 30:
        warnings.append(f"only {len(ok_rows)} usable iterations; a sigma figure "
                        "from so few is rough")

    if joint is None:
        headline = "no iteration could be judged against the spec"
    else:
        headline = (f"{joint['pass']} of {joint['iterations']} iterations meet "
                    f"every spec: yield {joint['yield']:.1%}, at least "
                    f"{joint['yield_lower_bound']:.1%} at {confidence:.0%} confidence")
    return {
        "headline": headline,
        "iterations": len(table.rows),
        "usable": len(ok_rows),
        "failed_iterations": len(failed),
        "metrics": metrics,
        "joint": joint,
        "warnings": warnings,
    }
