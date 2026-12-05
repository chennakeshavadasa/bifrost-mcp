"""Learning the circuit from the simulations already run.

Every results table Bifrost reads is a set of points: the design variables
and the corner a run was made at, and what it measured. Kept, they are
training data for a model of the block, which can then answer "what would
this metric be here?" without a simulation, and, more usefully, say how sure
it is.

The model is a Gaussian process per metric:

* **Matern 5/2 kernel with one length scale per input** (automatic relevance
  determination). Circuit metrics are smooth but not infinitely so, which is
  what Matern 5/2 assumes; a long length scale means the metric barely
  depends on that input, which is itself worth reporting.
* **Hyperparameters fitted to the data** by maximising the marginal
  likelihood, with a weak prior on the length scales so that ten points do
  not produce a confident wiggle. Plain numpy and BFGS on the analytic
  gradient: no heavy framework, nothing to install.
* **Honest uncertainty, checked.** Every prediction carries a standard
  deviation, and every fitted model carries its leave-one-out error and how
  often the true value fell inside its own 95 % band. A model that is
  confidently wrong is reported as such, not used quietly.
* **Extrapolation is flagged.** A point outside the range the data covers,
  far from every simulated point, or between the only two values an input
  was ever simulated at, is labelled; the number is the model's guess.

Monte Carlo tables are not used: their rows differ in statistical parameters
the table does not record, so they cannot teach a map from inputs to
metrics. They tell you the spread, which summarise_monte_carlo already does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import NormalDist

import numpy as np

#: Inputs read from a ROW that are categories rather than numbers.
CATEGORIES = ("process",)
#: Inputs always on a linear scale: a Celsius temperature has no meaningful
#: zero, so a ratio of two temperatures says nothing.
LINEAR = ("temp",)
#: ROW fields that are bookkeeping, never inputs.
NOT_INPUTS = ("iteration", "host", "shard", "read_over", "drive")
#: Above this many rows a model is fitted to the most recent ones: the cost is
#: cubic in the row count and old rows describe an older design.
MAX_ROWS = 400
#: A prediction this far (in the unit cube, per dimension) from every
#: simulated point is labelled as far from the data.
FAR = 0.25
_N = NormalDist()


class SurrogateError(ValueError):
    """A request the model cannot answer honestly."""


# ------------------------------------------------------------------ inputs
@dataclass
class Input:
    """One input dimension and how it maps onto the unit interval."""

    name: str
    low: float = 0.0
    high: float = 1.0
    scale: str = "lin"                 # lin | log | category
    levels: list[str] = field(default_factory=list)

    @property
    def width(self) -> int:
        return len(self.levels) if self.scale == "category" else 1

    def encode(self, value) -> list[float]:
        if self.scale == "category":
            if str(value) not in self.levels:
                raise SurrogateError(
                    f"{self.name}={value!r} was never simulated; known: {self.levels}")
            return [1.0 if str(value) == lvl else 0.0 for lvl in self.levels]
        x = float(value)
        if self.scale == "log":
            if x <= 0:
                raise SurrogateError(f"{self.name} is on a log scale; {x} is not positive")
            return [(math.log(x) - math.log(self.low))
                    / (math.log(self.high) - math.log(self.low))]
        return [(x - self.low) / (self.high - self.low)]

    def as_dict(self) -> dict:
        if self.scale == "category":
            return {"name": self.name, "levels": self.levels}
        return {"name": self.name, "min": self.low, "max": self.high, "scale": self.scale}


@dataclass
class Space:
    inputs: list[Input]

    @property
    def names(self) -> list[str]:
        return [i.name for i in self.inputs]

    @property
    def dims(self) -> int:
        return sum(i.width for i in self.inputs)

    def encode(self, point: dict) -> np.ndarray:
        missing = [i.name for i in self.inputs if i.name not in point]
        if missing:
            raise SurrogateError(f"give a value for {missing}")
        out: list[float] = []
        for inp in self.inputs:
            out += inp.encode(point[inp.name])
        return np.array(out, dtype=float)

    def encode_all(self, points: list[dict]) -> np.ndarray:
        return np.array([self.encode(p) for p in points], dtype=float).reshape(
            len(points), self.dims)

    @classmethod
    def infer(cls, points: list[dict]) -> Space:
        """The inputs that actually vary in the data, each on a sensible scale.

        An input with one value everywhere carries no information and is
        left out; a positive input spanning a factor of four or more is on a log
        scale, as sizes and currents are.
        """
        names: list[str] = []
        for p in points:
            for k in p:
                if k not in names:
                    names.append(k)
        inputs = []
        for name in names:
            values = [p.get(name) for p in points]
            if any(v is None for v in values):
                continue                      # not recorded on every row
            if name in CATEGORIES or not all(_is_number(v) for v in values):
                levels = sorted({str(v) for v in values})
                if len(levels) > 1:
                    inputs.append(Input(name, scale="category", levels=levels))
                continue
            nums = [float(v) for v in values]
            low, high = min(nums), max(nums)
            if high - low <= 1e-12 * max(1.0, abs(high)):
                continue
            scale = ("log" if name not in LINEAR and low > 0 and high / low >= 4
                     else "lin")
            inputs.append(Input(name, low, high, scale))
        return cls(inputs)

    def as_dict(self) -> list[dict]:
        return [i.as_dict() for i in self.inputs]


def _is_number(value) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return math.isfinite(float(value))
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------- the optimiser
def bfgs(f, x0: np.ndarray, *, iters: int = 200, gtol: float = 1e-6
         ) -> tuple[np.ndarray, float]:
    """Minimise f(x) -> (value, gradient) with BFGS and a backtracking line search."""
    x = np.array(x0, dtype=float)
    fx, g = f(x)
    h = np.eye(len(x))
    for _ in range(iters):
        if not np.all(np.isfinite(g)) or float(np.max(np.abs(g))) < gtol:
            break
        d = -h @ g
        if float(g @ d) >= 0:                 # not a descent direction: reset
            h = np.eye(len(x))
            d = -g
        step, accepted = 1.0, False
        for _ in range(30):
            xn = x + step * d
            fn, gn = f(xn)
            if np.isfinite(fn) and fn <= fx + 1e-4 * step * float(g @ d):
                accepted = True
                break
            step *= 0.5
        if not accepted:
            break
        s_, y_ = xn - x, gn - g
        sy = float(s_ @ y_)
        if sy > 1e-12:
            rho = 1.0 / sy
            eye = np.eye(len(x))
            h = (eye - rho * np.outer(s_, y_)) @ h @ (eye - rho * np.outer(y_, s_)) \
                + rho * np.outer(s_, s_)
        converged = abs(fx - fn) <= 1e-10 * (abs(fx) + 1e-10)
        x, fx, g = xn, fn, gn
        if converged:
            break
    return x, float(fx)


# ------------------------------------------------------------------- the GP
def matern52(a: np.ndarray, b: np.ndarray, lengths: np.ndarray) -> np.ndarray:
    diff = (a[:, None, :] - b[None, :, :]) / lengths
    r = np.sqrt(np.maximum(np.sum(diff * diff, axis=-1), 0.0))
    s5r = math.sqrt(5.0) * r
    return (1.0 + s5r + 5.0 / 3.0 * r * r) * np.exp(-s5r)


#: Bounds on the log hyperparameters (inputs in the unit cube, outputs
#: standardised): length scale, signal variance, noise variance. The search
#: runs on an unbounded variable mapped into these by a logistic function.
_LOG_LEN = (math.log(0.02), math.log(20.0))
_LOG_SIG = (math.log(0.05), math.log(20.0))
_LOG_NOISE = (math.log(1e-8), math.log(0.5))
#: Weak log-normal prior on each length scale: centred on half the range,
#: wide enough that the data decides once there is enough of it.
_PRIOR_MU, _PRIOR_SD = math.log(0.5), 1.5


def _bounds(d: int) -> tuple[np.ndarray, np.ndarray]:
    lo = np.array([_LOG_LEN[0]] * d + [_LOG_SIG[0], _LOG_NOISE[0]])
    hi = np.array([_LOG_LEN[1]] * d + [_LOG_SIG[1], _LOG_NOISE[1]])
    return lo, hi


def _to_theta(u: np.ndarray, lo, hi) -> tuple[np.ndarray, np.ndarray]:
    sig = 1.0 / (1.0 + np.exp(-np.clip(u, -50.0, 50.0)))
    return lo + (hi - lo) * sig, (hi - lo) * sig * (1.0 - sig)


def _to_u(theta: np.ndarray, lo, hi) -> np.ndarray:
    frac = np.clip((theta - lo) / (hi - lo), 1e-6, 1 - 1e-6)
    return np.log(frac / (1.0 - frac))


class GaussianProcess:
    """Regression with a Matern 5/2 kernel, one length scale per input."""

    def __init__(self) -> None:
        self.x = np.zeros((0, 0))
        self.y = np.zeros(0)
        self.mean = 0.0
        self.sd = 1.0
        self.lengths = np.zeros(0)
        self.signal = 1.0
        self.noise = 1e-6
        self._chol = None
        self._alpha = None

    # -- fitting -----------------------------------------------------------
    @staticmethod
    def _objective(theta: np.ndarray, x: np.ndarray, y: np.ndarray,
                   sq: np.ndarray, fit_noise: bool) -> tuple[float, np.ndarray]:
        """Negative log marginal likelihood (plus the prior) and its gradient."""
        n, d = x.shape
        lengths = np.exp(theta[:d])
        sig, noise = math.exp(theta[d]), math.exp(theta[d + 1])
        scaled = sq / (lengths ** 2)[None, None, :]
        r = np.sqrt(np.maximum(np.sum(scaled, axis=-1), 0.0))
        e = np.exp(-math.sqrt(5.0) * r)
        base = (1.0 + math.sqrt(5.0) * r + 5.0 / 3.0 * r * r) * e
        k = sig * base
        k[np.diag_indices(n)] += noise + 1e-10
        try:
            chol = np.linalg.cholesky(k)
        except np.linalg.LinAlgError:
            return math.inf, np.zeros_like(theta)
        inv_l = np.linalg.solve(chol, np.eye(n))
        inv = inv_l.T @ inv_l
        alpha = inv @ y
        nlml = 0.5 * float(y @ alpha) + float(np.sum(np.log(np.diag(chol))))
        nlml += 0.5 * float(np.sum(((theta[:d] - _PRIOR_MU) / _PRIOR_SD) ** 2))
        w = inv - np.outer(alpha, alpha)          # dNLML/dK = w / 2
        grad = np.zeros_like(theta)
        common = sig * (5.0 / 3.0) * (1.0 + math.sqrt(5.0) * r) * e
        for j in range(d):
            grad[j] = 0.5 * float(np.sum(w * common * scaled[:, :, j]))
        grad[:d] += (theta[:d] - _PRIOR_MU) / _PRIOR_SD ** 2
        grad[d] = 0.5 * float(np.sum(w * sig * base))
        grad[d + 1] = 0.5 * noise * float(np.trace(w)) if fit_noise else 0.0
        return nlml, grad

    def fit(self, x: np.ndarray, y: np.ndarray, *, noise: float | None = None,
            restarts: int = 3) -> GaussianProcess:
        x = np.asarray(x, dtype=float)
        y = np.asarray(y, dtype=float)
        if x.ndim != 2 or len(x) != len(y):
            raise SurrogateError("x must be rows of inputs, one per value of y")
        if len(y) < 3:
            raise SurrogateError("at least three simulated points are needed")
        if not np.all(np.isfinite(y)):
            raise SurrogateError("every value must be a finite number")
        self.x = x
        self.y = y
        self.mean = float(np.mean(y))
        self.sd = float(np.std(y)) or 1.0
        ys = (y - self.mean) / self.sd
        d = x.shape[1]
        sq = (x[:, None, :] - x[None, :, :]) ** 2
        lo, hi = _bounds(d)
        fixed_noise = math.log(noise) if noise else None
        if fixed_noise is not None:
            lo[-1] = hi[-1] = fixed_noise

        def f(u):
            theta, dtheta = _to_theta(u, lo, hi)
            val, g = self._objective(theta, x, ys, sq, fixed_noise is None)
            return val, g * dtheta

        best, best_val = None, math.inf
        for log_len in (math.log(0.5), math.log(0.15), math.log(2.0))[:max(1, restarts)]:
            theta0 = np.concatenate([np.full(d, log_len), [0.0],
                                     [fixed_noise if fixed_noise is not None
                                      else math.log(1e-4)]])
            u, val = bfgs(f, _to_u(theta0, lo, hi))
            if val < best_val:
                best, best_val = _to_theta(u, lo, hi)[0], val
        if best is None:
            raise SurrogateError("the model could not be fitted to these points")
        self.lengths = np.exp(best[:d])
        self.signal = math.exp(best[d])
        self.noise = math.exp(best[d + 1])
        k = self.signal * matern52(x, x, self.lengths)
        k[np.diag_indices_from(k)] += self.noise + 1e-10
        self._chol = np.linalg.cholesky(k)
        self._alpha = np.linalg.solve(self._chol.T, np.linalg.solve(self._chol, ys))
        return self

    # -- using it ----------------------------------------------------------
    def predict(self, xs: np.ndarray, *, with_noise: bool = False
                ) -> tuple[np.ndarray, np.ndarray]:
        """Mean and standard deviation at each row of xs, in the data's units."""
        if self._chol is None:
            raise SurrogateError("fit the model first")
        xs = np.atleast_2d(np.asarray(xs, dtype=float))
        ks = self.signal * matern52(xs, self.x, self.lengths)
        mu = ks @ self._alpha
        v = np.linalg.solve(self._chol, ks.T)
        var = self.signal - np.sum(v * v, axis=0)
        if with_noise:
            var = var + self.noise
        return (self.mean + self.sd * mu,
                self.sd * np.sqrt(np.maximum(var, 0.0)))

    def loo(self) -> tuple[np.ndarray, np.ndarray]:
        """Leave-one-out mean and sd at every training point, in closed form."""
        n = len(self.y)
        inv = np.linalg.solve(self._chol.T, np.linalg.solve(self._chol, np.eye(n)))
        diag = np.diag(inv)
        mu = (self.y - self.mean) / self.sd - self._alpha / diag
        return self.mean + self.sd * mu, self.sd * np.sqrt(1.0 / diag)

    def quality(self) -> dict:
        """How well the model predicts points it was not shown."""
        mu, sd = self.loo()
        resid = self.y - mu
        spread = float(np.std(self.y)) or 1.0
        rmse = float(np.sqrt(np.mean(resid ** 2)))
        z = np.abs(resid) / np.maximum(sd, 1e-300)
        inside = float(np.mean(z <= 1.96))
        r2 = 1.0 - float(np.sum(resid ** 2)) / max(float(np.sum((self.y - np.mean(self.y)) ** 2)), 1e-300)
        n = len(self.y)
        if n < 8:
            verdict = "too few points to judge; treat every prediction as rough"
        elif r2 < 0.5:
            verdict = "does not predict held-out points; do not rely on it"
        elif inside < 0.8:
            verdict = ("predicts the trend but its bands are too narrow: the "
                       "uncertainty it reports is overconfident")
        elif r2 < 0.9:
            verdict = "usable for direction, not for numbers near a limit"
        else:
            verdict = "predicts held-out points well and its bands hold"
        return {"points": n, "loo_rmse": rmse, "loo_rmse_rel": rmse / spread,
                "loo_r2": round(r2, 4), "inside_95_band": round(inside, 3),
                "verdict": verdict}


# --------------------------------------------------------- data and models
def rows_from_table(table, source: str = "") -> tuple[list[dict], str]:
    """Training rows from a parsed results table, or why there are none."""
    if getattr(table, "kind", "runs") == "mc":
        return [], ("a Monte Carlo table varies statistical parameters it does "
                    "not record, so it cannot teach a map from inputs to metrics")
    out = []
    for row in table.rows:
        if not row.ok:
            continue
        inputs = {}
        for key, value in row.extra.items():
            if key in NOT_INPUTS:
                continue
            inputs[key] = float(value) if _is_number(value) else str(value)
        metrics = {k: float(v) for k, v in row.metrics.items()
                   if v is not None and math.isfinite(v)}
        if metrics:
            out.append({"run": row.run, "inputs": inputs, "metrics": metrics,
                        "source": source})
    return out, "" if out else "no completed row with a number in it"


@dataclass
class Model:
    """A fitted surrogate for one bench: a space and a GP per metric."""

    bench: str
    space: Space
    gps: dict[str, GaussianProcess]
    rows: int
    skipped: dict[str, str] = field(default_factory=dict)
    lo: np.ndarray | None = None
    hi: np.ndarray | None = None
    x: np.ndarray | None = None
    #: Inputs simulated at fewer than three values, with those values (unit
    #: scale). Leave-one-out cannot see the gap: every held-out run has a
    #: twin at the same value, so the model looks perfect there and is
    #: guessing in between.
    sparse: dict[str, list[float]] = field(default_factory=dict)

    def quality(self) -> dict:
        return {m: gp.quality() for m, gp in self.gps.items()}

    def warnings(self) -> list[str]:
        return [f"{name}: only {len(levels)} values simulated; between them the model "
                "assumes a shape no run has shown, and its band does not know it"
                for name, levels in self.sparse.items()]

    def predict(self, points: list[dict], metrics: list[str] | None = None) -> list[dict]:
        names = metrics or sorted(self.gps)
        unknown = [m for m in names if m not in self.gps]
        if unknown:
            raise SurrogateError(f"no model for {unknown}; modelled: {sorted(self.gps)}")
        xs = self.space.encode_all(points)
        out = []
        for i, point in enumerate(points):
            entry: dict = {"at": point, "metrics": {}}
            for m in names:
                mu, sd = self.gps[m].predict(xs[i:i + 1])
                entry["metrics"][m] = {"mean": float(mu[0]), "sd": float(sd[0]),
                                       "band_95": [float(mu[0] - 1.96 * sd[0]),
                                                   float(mu[0] + 1.96 * sd[0])]}
            notes = self.where(xs[i])
            if notes:
                entry["extrapolating"] = notes
            out.append(entry)
        return out

    def where(self, feat: np.ndarray) -> list[str]:
        """Why a point is outside what the data can vouch for, if it is."""
        notes = []
        k = 0
        for inp in self.space.inputs:
            if inp.scale != "category" and not -0.02 <= feat[k] <= 1.02:
                notes.append(f"{inp.name} is outside the range simulated")
            elif inp.name in self.sparse and min(
                    abs(feat[k] - lvl) for lvl in self.sparse[inp.name]) > 1e-6:
                notes.append(f"{inp.name} lies between the only "
                             f"{len(self.sparse[inp.name])} values simulated")
            k += inp.width
        if self.x is not None and len(self.x):
            nearest = float(np.min(np.sqrt(np.sum((self.x - feat) ** 2, axis=1))))
            if nearest > FAR * math.sqrt(max(1, self.space.dims)):
                notes.append("far from every simulated point")
        return notes


def fit(bench: str, rows: list[dict], metrics: list[str] | None = None) -> Model:
    """Fit a model per metric to the rows of one bench."""
    rows = rows[-MAX_ROWS:]
    if len(rows) < 3:
        raise SurrogateError(f"{bench}: {len(rows)} usable row(s); at least three "
                             "simulated points are needed")
    space = Space.infer([r["inputs"] for r in rows])
    if not space.inputs:
        raise SurrogateError(
            f"{bench}: nothing varies between the runs, so there is nothing to "
            "learn a dependence on. Sweep a design variable or a corner first")
    x = space.encode_all([r["inputs"] for r in rows])
    wanted = metrics or sorted({m for r in rows for m in r["metrics"]})
    gps, skipped = {}, {}
    for m in wanted:
        have = [i for i, r in enumerate(rows) if m in r["metrics"]]
        if len(have) < 3:
            skipped[m] = f"measured in {len(have)} run(s)"
            continue
        y = np.array([rows[i]["metrics"][m] for i in have])
        if float(np.std(y)) <= 1e-12 * max(1.0, abs(float(np.mean(y)))):
            skipped[m] = "the same value in every run; nothing to model"
            continue
        gps[m] = GaussianProcess().fit(x[have], y)
    if not gps:
        raise SurrogateError(f"{bench}: no metric could be modelled: {skipped}")
    sparse, k = {}, 0
    for inp in space.inputs:
        if inp.scale != "category":
            levels = np.unique(np.round(x[:, k], 9))
            if len(levels) < 3:
                sparse[inp.name] = [float(v) for v in levels]
        k += inp.width
    return Model(bench, space, gps, len(rows), skipped, x=x, sparse=sparse)


def cdf(z):
    """Standard normal CDF, elementwise, without scipy."""
    z = np.asarray(z, dtype=float)
    return 0.5 * np.vectorize(math.erfc)(-z / math.sqrt(2.0))


def pdf(z):
    z = np.asarray(z, dtype=float)
    return np.exp(-0.5 * z * z) / math.sqrt(2.0 * math.pi)


def inv_cdf(p: float) -> float:
    return _N.inv_cdf(p)
