"""Surrogate-guided sizing: choose each simulation by what it is expected to gain.

The pattern search in ``optimiser.py`` spends its simulations on fixed
neighbours of the best point. This spends them where a model of the circuit,
fitted to every run so far, expects the most: first the region most likely
to meet the spec, then the point most likely to improve on the best
objective that does. That is Bayesian optimisation with constraints, and on
a smooth circuit it usually needs far fewer simulations.

The fences are the optimiser's, unchanged, and so is the meaning of better:

- It starts only on a block the ledger has cleared through block alone.
- It moves only design variables, within the designer's bounds (at most six,
  log or linear), one OCEAN script per round.
- **Better** is ``optimiser.score``: less total spec violation first, then
  the objective (or, without one, the largest smallest margin), then margin.
  A failed run or a missing number is never better.
- **It ends in a proposal**, and the proposal is a point that was actually
  simulated, never a model prediction. The model chooses where to look; only
  the simulator says what is there.

How a round is chosen:

* One Gaussian process per spec metric (and the objective), on the design
  variables mapped to the unit cube (log for sizes).
* The probability that a point meets every limit is the product of the
  per-limit probabilities from those models.
* Until a point meeting the spec has been simulated, the next points are the
  ones most likely to meet it. After that, with an objective: expected
  improvement on the objective times that probability; without one:
  expected improvement of the smallest margin, by sampling the models.
* A batch is chosen greedily: after each pick, nearby candidates are damped,
  so one script explores several places rather than one place several times.

The comparison with the pattern search is measured, not asserted: see
``benchmark/design``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from .ocean import SimTable
from .optimiser import (
    EPS,
    Candidate,
    OptimiseError,
    Variable,
    _limit_size,
    better,
    score,
)
from .surrogate import GaussianProcess, SurrogateError, cdf, pdf

#: Candidates scored for each pick: uniform in the box, plus local clouds
#: around the best points so far.
POOL = 3000
LOCAL = 400
#: Samples per candidate when the target is the smallest margin.
MARGIN_SAMPLES = 48
#: Radius (unit cube) within which a picked point damps its neighbours.
PENALTY_RADIUS = 0.1


@dataclass
class BayesOpt:
    name: str
    bench: str
    variables: list[Variable]
    spec: dict
    objective: dict | None
    max_sims: int = 40
    batch: int = 4
    seed: int = 0
    round: int = 0
    observed: list[Candidate] = field(default_factory=list)
    pending: list[Candidate] = field(default_factory=list)
    start: Candidate | None = None
    history: list[dict] = field(default_factory=list)
    first_feasible_at: int | None = None
    done: bool = False
    reason: str = ""

    def __post_init__(self) -> None:
        self._rng = np.random.default_rng(self.seed)
        self._limits = [(m, key, float(v)) for m, lim in self.spec.items()
                        for key, v in lim.items() if key in ("min", "max")
                        and v is not None]
        if not self._limits:
            raise OptimiseError("the spec has no limits to meet")

    # -- points ------------------------------------------------------------
    @property
    def sims(self) -> int:
        return len(self.observed)

    def _units(self, cand: Candidate) -> np.ndarray:
        return np.array([v.to_unit(cand.values[v.name]) for v in self.variables])

    def _point(self, label: str, u: np.ndarray) -> Candidate:
        return Candidate(label, {v.name: float(f"{v.from_unit(float(x)):.6g}")
                                 for v, x in zip(self.variables, u)})

    def _initial(self, q: int) -> list[Candidate]:
        """The start point and a Latin hypercube around the whole box."""
        d = len(self.variables)
        n = max(1, min(q, max(2 * d + 1, self.batch)) - 1)
        cut = (np.arange(n)[:, None] + self._rng.random((n, d))) / n
        for j in range(d):
            cut[:, j] = cut[self._rng.permutation(n), j]
        start = Candidate(f"b{self.round}_start",
                          {v.name: v.start for v in self.variables})
        return [start] + [self._point(f"b{self.round}_{k}", u) for k, u in enumerate(cut)]

    # -- the model ---------------------------------------------------------
    def _models(self) -> dict[str, GaussianProcess]:
        metrics = {m for m, _, _ in self._limits}
        if self.objective:
            metrics.add(self.objective["metric"])
        models = {}
        for m in sorted(metrics):
            pts = [c for c in self.observed
                   if c.metrics.get(m) is not None and math.isfinite(c.metrics[m])]
            if len(pts) < 3:
                raise SurrogateError(f"{m}: only {len(pts)} run(s) produced it")
            x = np.array([self._units(c) for c in pts])
            y = np.array([c.metrics[m] for c in pts])
            if float(np.std(y)) <= 1e-12 * max(1.0, abs(float(np.mean(y)))):
                y = y + 1e-9 * self._rng.standard_normal(len(y))
            models[m] = GaussianProcess().fit(x, y, restarts=2)
        return models

    def _feasible(self, c: Candidate) -> bool:
        return c.score is not None and c.score[0] <= EPS

    def _acquisition(self, models, pool: np.ndarray) -> tuple[np.ndarray, str]:
        preds = {m: models[m].predict(pool) for m in models}
        pf = np.ones(len(pool))
        for m, key, limit in self._limits:
            mu, sd = preds[m]
            sd = np.maximum(sd, 1e-12)
            z = (mu - limit) / sd if key == "min" else (limit - mu) / sd
            pf *= cdf(z)
        feasible = [c for c in self.observed if self._feasible(c)]
        if self.objective:
            if not feasible:
                return pf, "most likely to meet the spec"
            mu, sd = preds[self.objective["metric"]]
            sign = 1.0 if self.objective["goal"] == "min" else -1.0
            mu_c, sd = sign * mu, np.maximum(sd, 1e-12)
            best = min(c.score[1] for c in feasible)
            z = (best - mu_c) / sd
            ei = (best - mu_c) * cdf(z) + sd * pdf(z)
            return np.maximum(ei, 0.0) * pf, "expected improvement of the objective, where the spec is likely met"
        # Centring: expected improvement of the smallest normalised margin.
        draws = self._rng.standard_normal((MARGIN_SAMPLES, len(self._limits), 1))
        worst = np.full((MARGIN_SAMPLES, len(pool)), np.inf)
        for i, (m, key, limit) in enumerate(self._limits):
            mu, sd = preds[m]
            value = mu[None, :] + sd[None, :] * draws[:, i, :]
            sign = 1.0 if key == "min" else -1.0
            worst = np.minimum(worst, sign * (value - limit) / _limit_size(limit))
        best = max(-c.score[2] for c in self.observed if c.score is not None)
        ei = np.mean(np.maximum(worst - best, 0.0), axis=0)
        return ei, "expected improvement of the smallest margin"

    def _pool(self) -> np.ndarray:
        d = len(self.variables)
        parts = [self._rng.random((POOL, d))]
        ranked = sorted((c for c in self.observed if c.score is not None),
                        key=lambda c: c.score)
        for c in ranked[:3]:
            centre = self._units(c)
            for scale in (0.03, 0.12):
                parts.append(np.clip(centre + scale * self._rng.standard_normal((LOCAL, d)),
                                     0.0, 1.0))
        return np.vstack(parts)

    # -- rounds -------------------------------------------------------------
    def next_batch(self) -> list[Candidate]:
        """The points to simulate next, as one script."""
        if self.done:
            return []
        q = min(self.batch, self.max_sims - self.sims)
        if q <= 0:
            self.done, self.reason = True, f"used its {self.max_sims} simulations"
            return []
        self.round += 1
        if not self.observed:
            out = self._initial(min(self.max_sims, max(q, 2 * len(self.variables) + 1)))
            self.pending = out
            self.history.append({"round": self.round, "why": "start and a Latin hypercube",
                                 "candidates": len(out)})
            return out
        try:
            models = self._models()
        except SurrogateError as exc:
            self.done, self.reason = True, f"the model cannot be fitted: {exc}"
            return []
        pool = self._pool()
        seen = np.array([self._units(c) for c in self.observed])
        acq, why = self._acquisition(models, pool)
        near = np.min(np.sum((pool[:, None, :] - seen[None, :, :]) ** 2, axis=-1), axis=1)
        acq = np.where(near < 1e-6, 0.0, acq)
        top = float(np.max(acq)) if len(acq) else 0.0
        feasible = [c for c in self.observed if self._feasible(c)]
        if feasible and top <= self._tolerance(feasible):
            self.done = True
            self.reason = "converged: no point is expected to improve on the best by a useful amount"
            return []
        out = []
        for k in range(q):
            i = int(np.argmax(acq))
            if acq[i] <= 0 and out:
                break
            out.append(self._point(f"b{self.round}_{k}", pool[i]))
            dist2 = np.sum((pool - pool[i]) ** 2, axis=1)
            acq = acq * (1.0 - np.exp(-dist2 / (2 * PENALTY_RADIUS ** 2)))
        self.pending = out
        self.history.append({"round": self.round, "why": why, "candidates": len(out),
                             "best_acquisition": top})
        return out

    def _tolerance(self, feasible: list[Candidate]) -> float:
        if self.objective:
            best = min(abs(c.score[1]) for c in feasible)
            return 1e-4 * max(best, 1e-30)
        return 1e-4

    def take(self, table: SimTable) -> dict:
        """Score a round's results and keep every one of them as data."""
        if not self.pending:
            raise OptimiseError("no round is waiting for results")
        rows = {r.run: r for r in table.rows}
        for cand in self.pending:
            row = rows.get(cand.label)
            if row is None:
                cand.status = "missing"
                continue
            if not row.ok:
                cand.status = "failed"
                continue
            cand.metrics = dict(row.metrics)
            cand.score = score(cand.metrics, self.spec, self.objective)
            cand.status = "scored" if cand.score is not None else "incomplete"
        for cand in self.pending:
            self.observed.append(cand)
            if self.first_feasible_at is None and self._feasible(cand):
                self.first_feasible_at = self.sims
        if self.start is None and self.pending[0].label.endswith("_start"):
            self.start = self.pending[0]
        entry = {"round": self.round, "candidates": [c.as_dict() for c in self.pending],
                 "sims": self.sims}
        self.history[-1].update(sims=self.sims)
        self.pending = []
        if not any(c.score is not None for c in self.observed):
            self.done, self.reason = True, "no simulation produced every number the spec needs"
        elif self.sims >= self.max_sims:
            self.done, self.reason = True, f"used its {self.max_sims} simulations"
        return entry

    @property
    def best(self) -> Candidate | None:
        best = None
        for c in self.observed:
            if better(c.score, best.score if best else None):
                best = c
        return best

    def result(self) -> dict:
        out: dict = {"name": self.name, "bench": self.bench, "method": "bayesian",
                     "rounds": self.round, "simulations": self.sims,
                     "done": self.done, "reason": self.reason,
                     "first_meets_spec_at": self.first_feasible_at}
        if self.start is not None:
            out["start"] = self.start.as_dict()
        best = self.best
        if best is not None:
            out["best"] = best.as_dict()
            at_bound = [v.name for v in self.variables
                        if min(abs(v.to_unit(best.values[v.name])),
                               abs(1 - v.to_unit(best.values[v.name]))) < 1e-6]
            if at_bound:
                out["at_bound"] = at_bound
                out["at_bound_note"] = (
                    "the best point sits on a bound: the bound, or the model, is "
                    "what limits it. Widen it only if the designer agrees it is safe")
            out["meets_spec"] = self._feasible(best)
            out["note"] = ("the best point was simulated, not predicted: the model "
                           "only chose where to look")
        return out
