"""A closed-loop optimiser for final fine-tuning, and only that.

An optimiser pointed at an unverified circuit will happily find a sizing that
exploits a modelling artefact, so this one is fenced in:

- **It starts only on a block the ledger says works**: operating point and
  block-alone cleared. Fine-tuning, not design.
- **It moves design variables, within the designer's bounds.** The DUT's
  parameters that may change are design variables (``w=w_in`` on the
  devices of a scratch copy); each candidate is a set of ``desVar`` values in
  one OCEAN script, so the schematic is never edited while it searches.
- **It is a pattern search** (Hooke-Jeeves), deterministic and explainable:
  each round runs, as one script, the current best point's neighbours (two
  per variable) and the last successful move repeated; it moves to the best
  of them if that is better, otherwise halves the step. Sizes move on a log
  scale.
- **Better** means, first, less total violation of the spec (each limit
  normalised by its own size); among points meeting the spec, the
  designer's objective, or, if none, the largest smallest margin (centring);
  and between equals, the larger margin.
  A run that failed or has a missing number is never better.
- **It ends in a proposal.** Nothing is written; the designer applies it, and
  it goes through a confirming run, the operating point and the corners
  like any other change. A result sitting on a bound is flagged: the bound,
  or the model, is what limits it.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field

from .ocean import NAME_RE, SimTable

MAX_VARIABLES = 6
MIN_STEP = 1 / 64
SCALES = ("log", "lin")
EPS = 1e-9


class OptimiseError(ValueError):
    """A request the optimiser will not start or continue."""


@dataclass
class Variable:
    name: str
    low: float
    high: float
    start: float
    scale: str = "log"

    def to_unit(self, value: float) -> float:
        if self.scale == "log":
            return (math.log(value) - math.log(self.low)) / (
                math.log(self.high) - math.log(self.low))
        return (value - self.low) / (self.high - self.low)

    def from_unit(self, u: float) -> float:
        u = min(1.0, max(0.0, u))
        if self.scale == "log":
            return math.exp(math.log(self.low)
                            + u * (math.log(self.high) - math.log(self.low)))
        return self.low + u * (self.high - self.low)


def make_variables(spec: dict) -> list[Variable]:
    """{"w_in": {"min": 1e-6, "max": 8e-6, "start": 2e-6, "scale": "log"}}."""
    if not spec:
        raise OptimiseError("give the design variables to move, each with min, "
                            "max and start")
    if len(spec) > MAX_VARIABLES:
        raise OptimiseError(f"at most {MAX_VARIABLES} variables: each adds two "
                            "runs to every round. Fix the ones that matter least")
    out = []
    for name, entry in spec.items():
        if not NAME_RE.match(str(name)):
            raise OptimiseError(f"{name!r} is not a design variable name")
        if not isinstance(entry, dict):
            raise OptimiseError(f"{name}: give {{min, max, start}}")
        nums = {}
        for key in ("min", "max", "start"):
            value = entry.get(key)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise OptimiseError(f"{name}: {key} must be a number; the bounds "
                                    "are the designer's")
            nums[key] = float(value)
        scale = entry.get("scale", "log")
        if scale not in SCALES:
            raise OptimiseError(f"{name}: scale is one of {SCALES}")
        if not nums["min"] < nums["max"]:
            raise OptimiseError(f"{name}: min must be below max")
        if not nums["min"] <= nums["start"] <= nums["max"]:
            raise OptimiseError(f"{name}: start must lie within min and max")
        if scale == "log" and nums["min"] <= 0:
            raise OptimiseError(f"{name}: a log scale needs a positive min")
        out.append(Variable(str(name), nums["min"], nums["max"], nums["start"], scale))
    return out


def _limit_size(limit: float) -> float:
    return abs(limit) if limit else 1.0


def score(metrics: dict[str, float | None], spec: dict,
          objective: dict | None) -> tuple[float, float, float] | None:
    """(violation, cost, -margin): lower is better, in that order. None if
    any number the comparison needs is missing.

    The third term breaks ties in the objective by margin: of two points
    using the same power, the one further inside the spec is better. Without
    it the search cannot slide along a limit, where one variable must move to
    make room before another can save anything."""
    violation, margins = 0.0, []
    for metric, limits in spec.items():
        value = metrics.get(metric)
        if value is None or not math.isfinite(value):
            return None
        for key, sign in (("min", 1.0), ("max", -1.0)):
            limit = limits.get(key)
            if limit is None:
                continue
            margin = sign * (value - limit) / _limit_size(limit)
            margins.append(margin)
            violation += max(0.0, -margin)
    spare = -min(margins) if margins else 0.0
    if objective:
        value = metrics.get(objective["metric"])
        if value is None or not math.isfinite(value):
            return None
        cost = value if objective["goal"] == "min" else -value
    else:
        cost = spare
    return violation, cost, spare


def better(a: tuple | None, b: tuple | None) -> bool:
    """Is score a strictly better than score b, term by term?"""
    if a is None:
        return False
    if b is None:
        return True
    for x, y in zip(a, b):
        tol = EPS * max(1.0, abs(y))
        if x < y - tol:
            return True
        if x > y + tol:
            return False
    return False


@dataclass
class Candidate:
    label: str
    values: dict[str, float]
    metrics: dict[str, float | None] = field(default_factory=dict)
    score: tuple[float, float, float] | None = None
    status: str = "pending"
    #: The condition (a corner's label) it is run at; "" for the bench as drawn.
    corner: str = ""

    def as_dict(self) -> dict:
        out = {"label": self.label, "values": self.values, "status": self.status}
        if self.corner:
            out["corner"] = self.corner
        if self.metrics:
            out["metrics"] = self.metrics
        if self.score is not None:
            out["violation"], out["cost"], _ = self.score
        return out


@dataclass
class Optimisation:
    name: str
    bench: str
    variables: list[Variable]
    spec: dict
    objective: dict | None
    max_rounds: int = 20
    step: float = 0.25
    round: int = 0
    best: Candidate | None = None
    #: The best point before the last move, for the pattern step.
    previous: Candidate | None = None
    start: Candidate | None = None
    pending: list[Candidate] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    done: bool = False
    reason: str = ""

    def _point(self, label: str, units: dict[str, float]) -> Candidate:
        return Candidate(label, {v.name: float(f"{v.from_unit(units[v.name]):.6g}")
                                 for v in self.variables})

    def units(self, values: dict[str, float]) -> dict[str, float]:
        return {v.name: v.to_unit(values[v.name]) for v in self.variables}

    def next_round(self) -> list[Candidate]:
        """The candidates to run next: the start point first, then neighbours."""
        if self.done:
            return []
        self.round += 1
        out: list[Candidate] = []
        if self.best is None:
            first = Candidate(f"o{self.round}_start",
                              {v.name: v.start for v in self.variables})
            out.append(first)
            centre = self.units(first.values)
        else:
            centre = self.units(self.best.values)
        seen = {tuple(sorted(c.values.items())) for c in out}
        if self.best is not None:
            seen.add(tuple(sorted(self.best.values.items())))
        if self.previous is not None and self.best is not None:
            # Hooke-Jeeves: try the last successful move again, further.
            before = self.units(self.previous.values)
            units = {n: centre[n] + (centre[n] - before[n]) for n in centre}
            cand = self._point(f"o{self.round}_pattern", units)
            key = tuple(sorted(cand.values.items()))
            if key not in seen:
                seen.add(key)
                out.append(cand)
        k = 0
        for var in self.variables:
            for direction in (1, -1):
                units = dict(centre)
                units[var.name] = min(1.0, max(0.0, centre[var.name]
                                               + direction * self.step))
                cand = self._point(f"o{self.round}_{k}", units)
                key = tuple(sorted(cand.values.items()))
                if key in seen:
                    continue
                seen.add(key)
                out.append(cand)
                k += 1
        if not out:
            self.done, self.reason = True, "no new point to try within the bounds"
        self.pending = out
        return out

    def take(self, table: SimTable) -> dict:
        """Score a round's results, move or shrink, and say what happened."""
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
        if self.start is None and self.pending[0].label.endswith("_start"):
            self.start = self.pending[0]
            if self.start.score is None:
                self.done = True
                self.reason = ("the starting point did not produce every number "
                               "the spec needs; fix the bench before optimising")
        best_new = None
        for cand in self.pending:
            if better(cand.score, best_new.score if best_new else None):
                best_new = cand
        moved = False
        if self.best is None and best_new is not None:
            self.best, moved = best_new, best_new is not self.start
            if moved:
                self.previous = self.start
        elif best_new is not None and better(best_new.score, self.best.score):
            self.previous, self.best, moved = self.best, best_new, True
        if not moved:
            self.step /= 2
            self.previous = None
        entry = {"round": self.round, "step": self.step,
                 "moved": moved, "candidates": [c.as_dict() for c in self.pending]}
        self.history.append(entry)
        self.pending = []
        if not self.done:
            if self.best is None or self.best.score is None:
                self.done, self.reason = True, "no candidate produced every number"
            elif self.step < MIN_STEP:
                self.done, self.reason = True, "converged: the step is below 1/64 of the range"
            elif self.round >= self.max_rounds:
                self.done, self.reason = True, f"stopped after {self.max_rounds} rounds"
        return entry

    def result(self) -> dict:
        out: dict = {"name": self.name, "bench": self.bench, "rounds": self.round,
                     "done": self.done, "reason": self.reason, "step": self.step}
        if self.start is not None:
            out["start"] = self.start.as_dict()
        if self.best is not None:
            out["best"] = self.best.as_dict()
            at_bound = [v.name for v in self.variables
                        if min(abs(v.to_unit(self.best.values[v.name])),
                               abs(1 - v.to_unit(self.best.values[v.name]))) < 1e-6]
            if at_bound:
                out["at_bound"] = at_bound
                out["at_bound_note"] = (
                    "the best point sits on a bound: the bound, or the model, is "
                    "what limits it. Widen it only if the designer agrees it is safe")
            if self.best.score is not None and self.best.score[0] > EPS:
                out["meets_spec"] = False
            elif self.best.score is not None:
                out["meets_spec"] = True
        return out


def vet_objective(objective: dict | None) -> dict | None:
    if not objective:
        return None
    metric, goal = objective.get("metric"), objective.get("goal")
    if not isinstance(metric, str) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", metric):
        raise OptimiseError("objective: {\"metric\": name, \"goal\": \"min\" or \"max\"}")
    if goal not in ("min", "max"):
        raise OptimiseError("objective goal is \"min\" or \"max\"")
    return {"metric": metric, "goal": goal}
