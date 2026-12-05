"""Analytic stand-ins for circuits, with answers known by exhaustive search.

These are not simulations. They are textbook first-order models, chosen
because their true constrained optimum can be found exactly by evaluating a
dense grid, which is what lets an optimiser be scored on how close it got
and how many evaluations it spent. Each evaluation stands for one
simulation. Generic device constants only; no process is described.
"""

from __future__ import annotations

import numpy as np

KP = 200e-6        # A/V^2, transconductance parameter (generic)
LAMBDA_L = 0.08e-6  # m: channel-length modulation, lambda = LAMBDA_L / L
VDD = 1.8


def ota_5t(w_in: float, l_in: float, i_tail: float, cl: float = 1e-12) -> dict:
    """Five-transistor OTA, square law, mirror load equal to the pair."""
    i_d = i_tail / 2
    gm = np.sqrt(2 * KP * (w_in / l_in) * i_d)
    ro = l_in / (LAMBDA_L * i_d)
    return {
        "dc_gain_db": 20 * np.log10(gm * ro / 2),
        "ugbw_hz": gm / (2 * np.pi * cl),
        "vov_v": np.sqrt(2 * i_d / (KP * w_in / l_in)),
        "power_w": VDD * i_tail,
    }


OTA_5T = {
    "name": "ota_5t",
    "model": ota_5t,
    "variables": {
        "w_in": {"min": 1e-6, "max": 200e-6, "start": 10e-6, "scale": "log"},
        "l_in": {"min": 0.2e-6, "max": 4e-6, "start": 1e-6, "scale": "log"},
        "i_tail": {"min": 2e-6, "max": 400e-6, "start": 50e-6, "scale": "log"},
    },
    "spec": {"dc_gain_db": {"min": 40}, "ugbw_hz": {"min": 50e6},
             "vov_v": {"min": 0.1}},
    "objective": {"metric": "power_w", "goal": "min"},
    # Square law: gm = I_tail / Vov, so the bandwidth limit at the smallest
    # allowed overdrive sets the current; the gain limit then sets L, and Vov
    # sets W/L, all inside the bounds. Power = VDD * 2*pi*CL*UGBW*Vov.
    "known_optimum": VDD * 2 * np.pi * 1e-12 * 50e6 * 0.1,
}


def two_stage(w1: float, l1: float, i1: float, w6: float, i6: float,
              cc: float, cl: float = 2e-12) -> dict:
    """Miller two-stage OTA, square law, first-order poles."""
    gm1 = np.sqrt(2 * KP * (w1 / l1) * i1 / 2)
    gm6 = np.sqrt(2 * 0.5 * KP * (w6 / 0.5e-6) * i6)
    ro1 = l1 / (LAMBDA_L * i1 / 2)
    ro6 = 0.5e-6 / (LAMBDA_L * i6)
    a1, a2 = gm1 * ro1 / 2, gm6 * ro6 / 2
    ugbw = gm1 / (2 * np.pi * cc)
    p2 = gm6 / (2 * np.pi * cl)
    z = gm6 / (2 * np.pi * cc)
    pm = 90 - np.degrees(np.arctan(ugbw / p2)) - np.degrees(np.arctan(ugbw / z))
    return {
        "dc_gain_db": 20 * np.log10(a1 * a2),
        "ugbw_hz": ugbw,
        "phase_margin_deg": pm,
        "vov1_v": np.sqrt(2 * (i1 / 2) / (KP * w1 / l1)),
        "power_w": VDD * (i1 + i6),
    }


TWO_STAGE = {
    "name": "two_stage",
    "model": two_stage,
    "variables": {
        "w1": {"min": 1e-6, "max": 100e-6, "start": 10e-6, "scale": "log"},
        "l1": {"min": 0.3e-6, "max": 3e-6, "start": 1e-6, "scale": "log"},
        "i1": {"min": 2e-6, "max": 200e-6, "start": 20e-6, "scale": "log"},
        "w6": {"min": 2e-6, "max": 400e-6, "start": 40e-6, "scale": "log"},
        "i6": {"min": 5e-6, "max": 800e-6, "start": 100e-6, "scale": "log"},
        "cc": {"min": 0.2e-12, "max": 5e-12, "start": 1e-12, "scale": "log"},
    },
    "spec": {"dc_gain_db": {"min": 70}, "ugbw_hz": {"min": 20e6},
             "phase_margin_deg": {"min": 60}, "vov1_v": {"min": 0.1}},
    "objective": {"metric": "power_w", "goal": "min"},
}

CIRCUITS = {c["name"]: c for c in (OTA_5T, TWO_STAGE)}


def reference_optimum(circuit: dict, points: int, chunk: int = 2_000_000) -> dict:
    """The best objective meeting the spec on a dense grid of every variable.

    For the 5T OTA this lands within a grid step of the known optimum; for
    the two-stage it is the reference itself, and is labelled as a grid
    search, not as the true optimum.
    """
    names = list(circuit["variables"])
    axes = []
    for n in names:
        v = circuit["variables"][n]
        axes.append(np.geomspace(v["min"], v["max"], points) if v["scale"] == "log"
                    else np.linspace(v["min"], v["max"], points))
    total = points ** len(names)
    obj = circuit["objective"]
    best_val, best_at, feasible = np.inf, None, 0
    for lo in range(0, total, chunk):
        idx = np.unravel_index(np.arange(lo, min(total, lo + chunk)),
                               [points] * len(names))
        args = [axes[j][idx[j]] for j in range(len(names))]
        cols = circuit["model"](*args)
        ok = np.ones(len(idx[0]), dtype=bool)
        for metric, lim in circuit["spec"].items():
            if "min" in lim:
                ok &= cols[metric] >= lim["min"]
            if "max" in lim:
                ok &= cols[metric] <= lim["max"]
        feasible += int(ok.sum())
        vals = np.where(ok, cols[obj["metric"]] if obj["goal"] == "min"
                        else -cols[obj["metric"]], np.inf)
        i = int(np.argmin(vals))
        if vals[i] < best_val:
            best_val = float(vals[i])
            best_at = {n: float(a[i]) for n, a in zip(names, args)}
    value = best_val if obj["goal"] == "min" else -best_val
    return {"value": value, "at": best_at, "grid_points": total,
            "feasible_points": feasible, "method": f"grid, {points} per axis"}


def refine(circuit: dict, start: dict, *, evaluations: int = 20000,
           seed: int = 0) -> dict:
    """Polish a feasible point by random local search in log space.

    Used only to make the reference honest where the optimum lies between
    grid points: the reference is then the best point known, by any means,
    and is labelled that way.
    """
    rng = np.random.default_rng(seed)
    names = list(circuit["variables"])
    lo = np.log([circuit["variables"][n]["min"] for n in names])
    hi = np.log([circuit["variables"][n]["max"] for n in names])
    obj = circuit["objective"]
    sign = 1.0 if obj["goal"] == "min" else -1.0

    def value(x: np.ndarray) -> np.ndarray:
        cols = circuit["model"](*np.exp(x).T)
        ok = np.ones(len(x), dtype=bool)
        for metric, lim in circuit["spec"].items():
            if "min" in lim:
                ok &= cols[metric] >= lim["min"]
            if "max" in lim:
                ok &= cols[metric] <= lim["max"]
        return np.where(ok, sign * cols[obj["metric"]], np.inf)

    best = np.log([start[n] for n in names])
    best_val = float(value(best[None, :])[0])
    batch = 1000
    for k in range(max(1, evaluations // batch)):
        scale = 0.3 * (0.001 / 0.3) ** (k / max(1, evaluations // batch - 1))
        cand = np.clip(best + scale * (hi - lo) * rng.standard_normal((batch, len(names))),
                       lo, hi)
        vals = value(cand)
        i = int(np.argmin(vals))
        if vals[i] < best_val:
            best, best_val = cand[i], float(vals[i])
    return {"value": sign * best_val, "at": dict(zip(names, np.exp(best).tolist())),
            "method": f"grid best refined by {evaluations} local evaluations"}
