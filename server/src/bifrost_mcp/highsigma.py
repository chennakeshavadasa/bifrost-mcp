"""High-sigma yield: a rare failure rate from thousands of runs, not billions.

A 6-sigma failure rate is about one in a billion: plain Monte Carlo would
need billions of runs to see a handful of failures. Importance sampling
draws the runs where the failures are and corrects for the move with an
exact weight, so most samples say something about the failure rate.

The variation is a set of **variation variables**: design variables the
testbench uses to inject variation (an offset source in series with a gate,
a threshold shift, a current-factor multiplier), each its nominal plus its
sigma times an independent standard normal xi. Each round is one OCEAN
script of design-variable sets, exactly like the optimiser's.

1. **Explore.** Runs at the nominal point, along each axis and on shells out
   to 7 sigma teach a Gaussian process each spec metric as a function of xi.
2. **Find the most probable failure points.** On the model, a radial search
   from the nominal point in thousands of directions finds, in each, the
   nearest point that fails any limit, read pessimistically (one standard
   deviation towards failure), so a region the model is unsure of is checked
   rather than assumed safe. The nearest such point is the most probable
   failure point; its distance is the design's sigma to failure. Every
   separate region within one sigma of it is kept. These points are
   simulated, the model refitted and the search repeated until it settles.
3. **Sample.** xi is drawn from a mixture of unit normals centred on those
   points; every draw is simulated, and a failing one counts with weight
   phi(xi)/q(xi): how likely it is in reality over how likely it was to be
   drawn. The weighted mean is an unbiased estimate of the failure
   probability; its standard error gives the confidence interval.

What it is and what it is not:

- **An estimate, labelled as one**, with a 95 % confidence interval and the
  assumptions it rests on, never a bare number. The default yield statement
  stays the exact Clopper-Pearson bound from plain Monte Carlo
  (``corners.py``); this is opt-in.
- **The model only chooses where to sample.** Every pass or fail in the
  estimate is a simulation and the weights are exact, so a poor model costs
  samples (a wider interval), not correctness. The one exception is the
  main assumption: a failure region the search never found is not sampled,
  so it is missing from the estimate. The result lists the regions sampled.
- A simulation that failed, or returned no value for a spec metric, is
  counted as a circuit failure (the pessimistic reading) and reported.
- A round none of whose runs produced a number says the bench or the
  simulator is broken, not the circuit: a mission drops it (:meth:`drop`)
  rather than count every run in it as a failure, and reports it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .corners import vet_spec
from .ocean import NAME_RE, SimTable
from .optimiser import Candidate, _limit_size
from .surrogate import GaussianProcess, SurrogateError, inv_cdf

MAX_VARIATIONS = 12
#: xi is divided by this before the model sees it, so +-8 sigma spans the
#: range the Gaussian process's length-scale bounds were set for.
XI_SCALE = 8.0
#: The radial search looks this far out, in sigma.
R_MAX = 8.0
RADII = np.arange(0.5, R_MAX + 1e-9, 0.25)
#: Directions tried per search, before local refinement.
DIRECTIONS = 2000
#: Pessimism of the search: the margin read one standard deviation low.
KAPPA = 1.0
#: Regions within this many sigma of the nearest are kept as shifts.
REGION_SPAN = 1.0
#: Two directions closer than this (cosine) are one region.
SAME_REGION = 0.8
MAX_REGIONS = 6
#: Random directions probed at the nearest-failure radius each round, so a
#: region the model has not seen gets a chance to show itself.
PROBES = 4
#: The search has settled when the nearest failure moves less than this.
SETTLED = 0.1
#: Below these the interval is not trusted.
MIN_FAILS = 30
MIN_SAMPLES = 500
MAX_SHARE = 0.1
Z95 = 1.959963984540054


class HighSigmaError(ValueError):
    """A request the high-sigma run will not start or continue."""


@dataclass
class Variation:
    name: str
    nominal: float
    sigma: float

    def value(self, xi: float) -> float:
        return float(f"{self.nominal + self.sigma * xi:.9g}")

    def xi(self, value: float) -> float:
        return (value - self.nominal) / self.sigma


def make_variations(spec: dict) -> list[Variation]:
    """{"dvth_m1": {"nominal": 0, "sigma": 0.003}, ...}."""
    if not spec:
        raise HighSigmaError("give the variation variables, each with nominal and "
                             "sigma")
    if len(spec) > MAX_VARIATIONS:
        raise HighSigmaError(f"at most {MAX_VARIATIONS} variation variables: the "
                             "search for failure regions does not scale further")
    out = []
    for name, entry in spec.items():
        if not NAME_RE.match(str(name)):
            raise HighSigmaError(f"{name!r} is not a design variable name")
        if not isinstance(entry, dict):
            raise HighSigmaError(f"{name}: give {{nominal, sigma}}")
        nums = {}
        for key in ("nominal", "sigma"):
            value = entry.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)) \
                    or not math.isfinite(value):
                raise HighSigmaError(f"{name}: {key} must be a number")
            nums[key] = float(value)
        if nums["sigma"] <= 0:
            raise HighSigmaError(f"{name}: sigma must be positive")
        out.append(Variation(str(name), nums["nominal"], nums["sigma"]))
    return out


def _unit(v: np.ndarray) -> np.ndarray:
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def _predict(gp: GaussianProcess, xs: np.ndarray, chunk: int = 2048):
    if not len(xs):
        return np.zeros(0), np.zeros(0)
    mus, sds = [], []
    for i in range(0, len(xs), chunk):
        mu, sd = gp.predict(xs[i:i + chunk])
        mus.append(mu)
        sds.append(sd)
    return np.concatenate(mus), np.concatenate(sds)


@dataclass
class HighSigma:
    name: str
    bench: str
    variations: list[Variation]
    spec: dict
    max_sims: int = 3000
    explore_sims: int | None = None
    batch: int = 250
    target: float = 0.1
    seed: int = 0
    #: Put before every run label, so the estimates of several conditions
    #: (a mission's corners) can share one script.
    prefix: str = ""
    stage: str = "explore"
    round: int = 0
    done: bool = False
    reason: str = ""
    pending: list[Candidate] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        vet_spec(self.spec)
        self._limits = [(m, key, float(v)) for m, lim in self.spec.items()
                        for key, v in lim.items() if key in ("min", "max")
                        and v is not None]
        if not self._limits:
            raise HighSigmaError("the spec has no limits")
        if not 0 < self.target < 1:
            raise HighSigmaError("target is the 95 % half-width as a fraction of "
                                 "the estimate, between 0 and 1")
        d = len(self.variations)
        if self.explore_sims is None:
            self.explore_sims = max(60, 12 * d)
        if self.max_sims < self.explore_sims + MIN_SAMPLES:
            raise HighSigmaError(f"max_sims must leave at least {MIN_SAMPLES} samples "
                                 f"after {self.explore_sims} exploring runs")
        self._rng = np.random.default_rng(self.seed)
        self._xi: dict[str, np.ndarray] = {}
        self.explored: list[Candidate] = []
        self.nearest: list[float] = []
        self.regions: list[dict] = []
        self._logw: list[float] = []
        self._fail: list[bool] = []
        self.failed_runs = 0
        self.dropped_runs = 0
        #: True once the interval is within the target (the end it aims for).
        self.reached = False
        self.nominal: Candidate | None = None

    # -- bookkeeping --------------------------------------------------------
    @property
    def dims(self) -> int:
        return len(self.variations)

    @property
    def sims(self) -> int:
        return len(self.explored) + len(self._logw)

    def _point(self, label: str, xi: np.ndarray) -> Candidate:
        label = self.prefix + label
        values = {v.name: v.value(float(x)) for v, x in zip(self.variations, xi)}
        # The weight must belong to the point actually simulated, after rounding.
        self._xi[label] = np.array([v.xi(values[v.name]) for v in self.variations])
        return Candidate(label, values)

    def _fails(self, metrics: dict) -> bool:
        for m, key, limit in self._limits:
            value = metrics.get(m)
            if value is None or not math.isfinite(value):
                return True
            if (value < limit) if key == "min" else (value > limit):
                return True
        return False

    # -- the model ----------------------------------------------------------
    def _models(self) -> dict[str, GaussianProcess]:
        models = {}
        for m in sorted({m for m, _, _ in self._limits}):
            pts = [c for c in self.explored if c.status == "ok"
                   and c.metrics.get(m) is not None and math.isfinite(c.metrics[m])]
            if len(pts) < 5:
                raise SurrogateError(f"{m}: only {len(pts)} run(s) produced it")
            x = np.array([self._xi[c.label] for c in pts]) / XI_SCALE
            y = np.array([c.metrics[m] for c in pts])
            models[m] = GaussianProcess().fit(x, y, restarts=2)
        return models

    def _margin(self, models, xs: np.ndarray) -> np.ndarray:
        """The smallest normalised margin, read KAPPA sigma towards failure."""
        preds = {m: _predict(gp, xs / XI_SCALE) for m, gp in models.items()}
        worst = np.full(len(xs), np.inf)
        for m, key, limit in self._limits:
            mu, sd = preds[m]
            sign = 1.0 if key == "min" else -1.0
            worst = np.minimum(worst, (sign * (mu - limit) - KAPPA * sd)
                               / _limit_size(limit))
        return worst

    def _radial(self, models, dirs: np.ndarray) -> np.ndarray:
        """The nearest failing radius along each direction (inf if none)."""
        n, d = dirs.shape
        g = self._margin(models, (dirs[:, None, :] * RADII[None, :, None]).reshape(-1, d))
        fails = g.reshape(n, len(RADII)) < 0
        has = fails.any(axis=1)
        first = np.argmax(fails, axis=1)
        idx = np.where(has)[0]
        lo = np.where(first[idx] > 0, RADII[np.maximum(first[idx] - 1, 0)], 0.0)
        hi = RADII[first[idx]].astype(float)
        for _ in range(12):
            mid = (lo + hi) / 2
            f = self._margin(models, dirs[idx] * mid[:, None]) < 0
            hi, lo = np.where(f, mid, hi), np.where(f, lo, mid)
        r = np.full(n, np.inf)
        r[idx] = hi
        return r

    def _search(self, models) -> list[dict]:
        """The separate failure regions near the nominal point, nearest first."""
        d = self.dims
        eye = np.eye(d)
        dirs = np.vstack([eye, -eye, _unit(self._rng.standard_normal((DIRECTIONS, d)))])
        r = self._radial(models, dirs)
        for spread in (0.15, 0.05):                       # refine the best directions
            if not np.isfinite(r).any():
                break
            top = dirs[np.argsort(r)[:30]]
            local = _unit(np.repeat(top, 30, axis=0)
                          + spread * self._rng.standard_normal((30 * len(top), d)))
            dirs = np.vstack([dirs, local])
            r = np.concatenate([r, self._radial(models, local)])
        order = np.argsort(r)
        if not np.isfinite(r[order[0]]):
            return []
        nearest = float(r[order[0]])
        regions: list[dict] = []
        for i in order:
            if r[i] > nearest + REGION_SPAN or len(regions) >= MAX_REGIONS:
                break
            if all(float(dirs[i] @ reg["direction"]) < SAME_REGION for reg in regions):
                regions.append({"direction": dirs[i], "beta": float(r[i]),
                                "xi": dirs[i] * r[i]})
        weights = np.array([math.exp(-(reg["beta"] ** 2 - nearest ** 2) / 2)
                            for reg in regions])
        share = 0.5 / len(regions) + 0.5 * weights / weights.sum()
        for reg, s in zip(regions, share):
            reg["share"] = float(s)
        return regions

    # -- rounds -------------------------------------------------------------
    def _initial(self) -> list[Candidate]:
        d = self.dims
        eye = np.eye(d)
        out = [self._point(f"h{self.round}_nominal", np.zeros(d))]
        for k, xi in enumerate(np.vstack([3 * eye, -3 * eye])):
            out.append(self._point(f"h{self.round}_axis{k}", xi))
        shells = (2.0, 4.0, 5.0, 6.0, 7.0)
        dirs = _unit(self._rng.standard_normal((max(10, 2 * d), d)))
        for k, u in enumerate(dirs):
            out.append(self._point(f"h{self.round}_shell{k}", u * shells[k % len(shells)]))
        return out

    def next_batch(self) -> list[Candidate]:
        """The design-variable sets to simulate next, as one script."""
        if self.done:
            return []
        left = self.max_sims - self.sims
        if left <= 0:
            self.done, self.reason = True, f"used its {self.max_sims} simulations"
            return []
        self.round += 1
        if self.stage == "explore":
            out = self._explore(left)
            if out is not None:
                self.pending = out
                return out
            if self.done:
                return []
        q = min(self.batch, left)
        shifts = np.array([reg["xi"] for reg in self.regions])
        share = np.array([reg["share"] for reg in self.regions])
        comp = self._rng.choice(len(shifts), size=q, p=share / share.sum())
        xs = shifts[comp] + self._rng.standard_normal((q, self.dims))
        out = [self._point(f"h{self.round}_{k}", x) for k, x in enumerate(xs)]
        self.pending = out
        self.history.append({"round": self.round, "stage": "sample", "candidates": q})
        return out

    def _explore(self, left: int) -> list[Candidate] | None:
        """An exploring round, or None once it is time to sample."""
        if not self.explored:
            out = self._initial()[:left]
            self.history.append({"round": self.round, "stage": "explore",
                                 "why": "nominal, axes and shells out to 7 sigma",
                                 "candidates": len(out)})
            return out
        try:
            models = self._models()
        except SurrogateError as exc:
            self.done, self.reason = True, f"the model cannot be fitted: {exc}"
            return None
        regions = self._search(models)
        if not regions:
            self.done = True
            self.reason = (f"no failure within {R_MAX:g} sigma on the model: "
                           "the failure rate is predicted, not estimated, to be "
                           f"below about {math.erfc(R_MAX / math.sqrt(2)) / 2:.0e}")
            return None
        nearest = regions[0]["beta"]
        settled = (bool(self.nearest) and abs(nearest - self.nearest[-1]) < SETTLED
                   and len(regions) == len(self.regions))
        self.nearest.append(nearest)
        self.regions = regions
        budget = min(left, self.explore_sims - len(self.explored))
        if settled or budget <= 0:
            self.stage = "sample"
            self.history.append({"round": self.round, "stage": "sample",
                                 "why": "settled" if settled else "exploring budget used",
                                 "nearest_failure_sigma": nearest,
                                 "regions": len(regions)})
            return None
        out = [self._point(f"h{self.round}_mpfp{k}", reg["xi"])
               for k, reg in enumerate(regions)]
        probes = _unit(self._rng.standard_normal((PROBES, self.dims))) * nearest
        out += [self._point(f"h{self.round}_probe{k}", x) for k, x in enumerate(probes)]
        out = out[:budget]
        self.history.append({"round": self.round, "stage": "explore",
                             "why": "simulate the most probable failure points",
                             "nearest_failure_sigma": nearest,
                             "regions": len(regions), "candidates": len(out)})
        return out

    def take(self, table: SimTable) -> dict:
        """Score a round: every run is a pass, a failure, or a run that failed."""
        if not self.pending:
            raise HighSigmaError("no round is waiting for results")
        rows = {r.run: r for r in table.rows}
        fails = errors = 0
        for cand in self.pending:
            row = rows.get(cand.label)
            if row is None or not row.ok:
                cand.status = "missing" if row is None else "failed"
                errors += 1
                fail = True
            else:
                cand.metrics = dict(row.metrics)
                cand.status = "ok"
                fail = self._fails(cand.metrics)
            fails += fail
            if self.stage == "explore":
                self.explored.append(cand)
            else:
                xi = self._xi.pop(cand.label)
                self._logw.append(self._log_weight(xi))
                self._fail.append(fail)
                self.failed_runs += cand.status != "ok"
        entry = {"round": self.round, "stage": self.stage, "runs": len(self.pending),
                 "failing": fails, "did_not_run": errors}
        self.history[-1].update(failing=fails, did_not_run=errors)
        if self.stage == "explore" and self.nominal is None:
            self.nominal = self.pending[0]
            if self.nominal.status != "ok" or self._fails(self.nominal.metrics):
                self.done = True
                self.reason = ("the nominal point does not meet the spec: this is "
                               "not a rare failure. Fix the design, then check it "
                               "with corners and plain Monte Carlo first")
        self.pending = []
        if self.stage == "sample" and not self.done:
            est = self.estimate()
            n = len(self._logw)
            if (n >= MIN_SAMPLES and est["failing_samples"] >= MIN_FAILS
                    and est["relative_half_width"] is not None
                    and est["relative_half_width"] <= self.target):
                self.done = self.reached = True
                self.reason = (f"reached the target: the 95 % interval is within "
                               f"{self.target:.0%} of the estimate")
        if not self.done and self.sims >= self.max_sims:
            self.done, self.reason = True, f"used its {self.max_sims} simulations"
        return entry

    def drop(self, why: str) -> dict:
        """Forget the round in flight, unscored: none of it is in the estimate.

        For a round none of whose runs produced a number (a log that reports
        trouble, a corner whose models will not load). Scored, every run in
        it would count as a failure with its weight, and one such round
        would swamp the estimate. Dropping a whole round leaves the samples
        that are kept independent draws, so the estimate stays unbiased as
        long as the trouble did not depend on where the runs were."""
        if not self.pending:
            raise HighSigmaError("no round is waiting for results")
        for cand in self.pending:
            self._xi.pop(cand.label, None)
            cand.status = "dropped"
        n = len(self.pending)
        self.dropped_runs += n
        last = self.history[-1] if self.history else {}
        if self.stage == "explore" and "nearest_failure_sigma" in last and self.nearest:
            # Its search was never checked by a simulation: the next search,
            # on the same model, must not count as settled against it.
            self.nearest.pop()
        last.update(dropped=why)
        self.pending = []
        return {"round": self.round, "stage": self.stage, "runs": n, "dropped": why}

    def _log_weight(self, xi: np.ndarray) -> float:
        shifts = np.array([reg["xi"] for reg in self.regions])
        share = np.array([reg["share"] for reg in self.regions])
        terms = np.log(share / share.sum()) - 0.5 * np.sum((xi - shifts) ** 2, axis=1)
        top = float(np.max(terms))
        return -0.5 * float(xi @ xi) - (top + math.log(float(np.sum(np.exp(terms - top)))))

    # -- the answer ---------------------------------------------------------
    def estimate(self) -> dict:
        n = len(self._logw)
        out: dict = {"samples": n, "failing_samples": int(sum(self._fail)),
                     "failure_probability": None, "ci95": None,
                     "relative_half_width": None}
        if n < 2:
            return out
        w = np.exp(np.array(self._logw)) * np.array(self._fail, dtype=float)
        p = float(np.mean(w))
        se = float(np.std(w, ddof=1) / math.sqrt(n))
        out["failure_probability"] = p
        out["standard_error"] = se
        if p > 0:
            out["ci95"] = [max(0.0, p - Z95 * se), p + Z95 * se]
            out["relative_half_width"] = Z95 * se / p
            wf = w[w > 0]
            out["effective_failing_samples"] = float(wf.sum() ** 2 / np.sum(wf ** 2))
            out["largest_share"] = float(wf.max() / wf.sum())
        return out

    def result(self) -> dict:
        est = self.estimate()
        out: dict = {"name": self.name, "bench": self.bench,
                     "kind": "estimate",
                     "method": ("importance sampling: a mixture of unit normals "
                                "centred on the most probable failure points the "
                                "model found, every sample simulated"),
                     "stage": self.stage, "rounds": self.round,
                     "simulations": self.sims, "exploring_runs": len(self.explored),
                     "done": self.done, "reason": self.reason,
                     "variations": [{"name": v.name, "nominal": v.nominal,
                                     "sigma": v.sigma} for v in self.variations]}
        if self.nearest:
            out["nearest_failure_sigma_model"] = self.nearest[-1]
            out["nearest_failure_sigma_by_round"] = self.nearest
        if self.regions:
            out["regions"] = [{"at": {v.name: v.value(float(x))
                                      for v, x in zip(self.variations, reg["xi"])},
                               "sigma": reg["beta"], "share": reg["share"]}
                              for reg in self.regions]
        out.update(est)
        out["simulations_that_did_not_run"] = self.failed_runs
        if self.dropped_runs:
            out["simulations_dropped"] = self.dropped_runs
        p = est["failure_probability"]
        if p is not None and p > 0:
            lo, hi = est["ci95"]
            out["sigma_equivalent"] = -inv_cdf(p)
            out["sigma_ci95"] = [-inv_cdf(min(hi, 0.5)),
                                 -inv_cdf(lo) if lo > 0 else None]
            out["yield_estimate"] = 1.0 - p
        out["verdict"] = self._verdict(est)
        out["assumptions"] = [
            ("the variation is Gaussian: each variation variable is its nominal "
             "plus its sigma times an independent standard normal"),
            (f"the failure regions are the ones found: {len(self.regions)} region(s) "
             f"within {REGION_SPAN:g} sigma of the nearest were sampled; a region "
             "the search did not find is not in the estimate"),
            ("the interval is the normal approximation to the weighted mean; it is "
             f"trusted only with at least {MIN_FAILS} failing samples and no single "
             f"sample carrying more than {MAX_SHARE:.0%} of the estimate"),
            "a simulation that did not run, or returned no value, counts as a failure",
            ("the model only chose where to sample: every pass and fail in the "
             "estimate is a simulation, and the weights are exact"),
        ]
        if p is not None and p > 0:
            lo, hi = est["ci95"]
            out["headline"] = (
                f"estimated failure rate {p:.3g} (95 % interval {lo:.3g} to "
                f"{hi:.3g}), about {out['sigma_equivalent']:.2f} sigma, from "
                f"{self.sims} simulations ({len(self.explored)} exploring, "
                f"{est['samples']} sampled). An estimate, not a bound")
        elif est["samples"]:
            out["headline"] = (f"no failing sample in {est['samples']}: no estimate")
        else:
            out["headline"] = "no estimate yet"
        return out

    def _verdict(self, est: dict) -> str:
        if not est["samples"]:
            return "not sampled yet"
        if est["failing_samples"] == 0:
            return ("no sample failed although the samples were centred on the "
                    "predicted failure points: the model is wrong about where the "
                    "failures are. Do not use this; run more exploring runs")
        if est["failing_samples"] < MIN_FAILS:
            return (f"rough: only {est['failing_samples']} failing samples, too few "
                    "for the interval to be trusted; run more samples")
        if est.get("largest_share", 0) > MAX_SHARE:
            return ("rough: one sample carries "
                    f"{est['largest_share']:.0%} of the estimate, so a failure "
                    "region may be poorly covered; run more samples")
        if est["failing_samples"] < 0.05 * est["samples"]:
            return ("estimate with a 95 % interval, but few samples failed: the "
                    "shifts are not on the failure boundary and the interval is wide")
        return "estimate with a 95 % confidence interval"
