"""Race task 4's circuit: the SKY130 5T OTA's input offset under threshold
mismatch, a simulator that runs many operating points in one ngspice, and
the reference failure rates an estimate is checked against.

The circuit is the 5T OTA race task 3's mission proposed for seed 0
(benchmark/results/design_race.json, to six figures), in
benchmark/design/sky130.py's unity-gain bench: the output is fed back to
the inverting input through 1 GH, so the amplifier sits where it would, and
V(out) - V(inp) at the operating point is its input-referred offset,
systematic part included.

Variation: a threshold shift on each device that sets the offset, the input
pair (M1, M2) and the load mirror (M3, M4), as a DC source in series with
its gate (the usual way to model a threshold mismatch, with any model).
Each is 0 plus sigma times a standard normal, sigma = A_VT / sqrt(2 W L),
Pelgrom's law for one device, with A_VT = 5 mV um. That constant is an
assumption of this benchmark, not SKY130's mismatch model, which this does
not use. The spec: the offset within +/- LIMIT. The corners: SKY130's tt,
ss, ff, sf and fs, at 27 C.

The simulator (``OffsetSim``): one ngspice per core, each running its share
of a batch one run after another in the same process (alter the four
sources, op, print the offset and the supply current to twelve digits): about 0.4 ms a run
once the models are loaded (about 0.08 s). A run whose operating point is
not found reads None.

The reference (``reference``), for each corner and each side of the limit:
line sampling with Gauss-Hermite quadrature, a different method from the
one Bifrost's estimate uses (importance sampling around the failure points
a model of its runs finds). The most probable failure point u* is found by
the HL-RF iteration (central differences); then for each node v of an
n x n x n Gauss-Hermite grid on the plane through the origin across u*'s
direction a, the distance c(v) along a at which the offset reaches the
limit is found by the secant method, and the side's failure rate is the
weighted sum of Phi(-c(v)). That is exact when, along each line, the
offset crosses the limit once (checked: it falls on every line, and every
root is found), up to the quadrature, whose size is shown by the change
from n = 5 to n = 7. The method itself is checked where plain Monte Carlo
can reach: at a limit failing about 2 % of the time, against 200,000 plain
runs a corner.

    export SKY130_PDK=<dir>/sky130A          # see benchmark/design/sky130.py
    python3 benchmark/yield/sky130_offset.py [cores, e.g. 0,1,2,3]

writes benchmark/results/yield_reference.json (about four minutes on four
cores, most of it the plain Monte Carlo check).
"""

from __future__ import annotations

import itertools
import json
import math
import queue
import re
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "benchmark" / "design"))

import sky130 as sk  # noqa: E402

#: Race task 3's seed-0 proposal, metres and amperes.
DESIGN = {"w_in": 9e-05, "l_in": 6.70003e-07, "w_ld": 1.25461e-05, "l_ld": 6.16681e-07,
          "w_tail": 6.6851e-06, "i_tail": 2.94363e-05}
#: Pelgrom's constant, V m (5 mV um): assumed, not the PDK's.
A_VT = 5e-9
CORNERS = ("tt", "ss", "ff", "sf", "fs")
TEMP = 27.0
#: The spec: |offset| at most this, volts. Set so that every corner fails
#: near 5 sigma (see the reference).
LIMIT = 8e-3
METRIC = "offset_v"
#: The measure as a designer writes it for this bench in OCEAN.
EXPR = 'VDC("/out") - VDC("/inp")'
DEVICES = ("m1", "m2", "m3", "m4")
#: ngspice's default reltol (1e-3) leaves up to 12 uV of noise in the offset
#: (measured: second differences along a line, 1 % of the offset's sigma),
#: enough to break a finite difference; at 1e-6 it is about 1e-11 V.
OPTIONS = ".options reltol=1e-6"
#: Runs in one ngspice at most (a longer control block only costs parsing).
MAX_PER_JOB = 5000
OUT = ROOT / "benchmark" / "results" / "yield_reference.json"


def _sigma(w: float, l: float) -> float:
    return float(f"{A_VT / math.sqrt(2.0 * w * l):.4g}")


#: Each device's threshold shift: the variation variables, as the tools take them.
VARIATIONS = {
    "dvt_m1": {"nominal": 0.0, "sigma": _sigma(DESIGN["w_in"], DESIGN["l_in"])},
    "dvt_m2": {"nominal": 0.0, "sigma": _sigma(DESIGN["w_in"], DESIGN["l_in"])},
    "dvt_m3": {"nominal": 0.0, "sigma": _sigma(DESIGN["w_ld"], DESIGN["l_ld"])},
    "dvt_m4": {"nominal": 0.0, "sigma": _sigma(DESIGN["w_ld"], DESIGN["l_ld"])},
}
SIGMAS = np.array([VARIATIONS[f"dvt_{d}"]["sigma"] for d in DEVICES])
SPEC = {METRIC: {"min": -LIMIT, "max": LIMIT}}


def _um(x: float) -> str:
    return f"{x * 1e6:.6g}"


def netlist(include: list[str], temp: float, shifts: list[tuple[float, ...]]) -> str:
    """The bench, then one operating point per set of four threshold shifts.

    A shift d raises a device's threshold magnitude by d: the NMOS gate sits
    d below its net, the PMOS gate d above. Every op starts from a clean
    slate (destroy all), so a run whose op fails has no v(out) and prints no
    number, instead of the last run's."""
    v = DESIGN
    lines = [
        "* 5T OTA offset, SKY130 1.8 V devices", *include, OPTIONS, f".temp {temp:g}",
        f"VDD vdd 0 {sk.VDD}", "Vin inp 0 dc 0.9", "Lfb out inn 1e9", "Cg inn 0 1",
        "VT1 inp g1 dc 0", "VT2 inn g2 dc 0", "VT3 g3 x dc 0", "VT4 g4 x dc 0",
        f"XM1 x g1 tail 0 {sk.NFET} W={_um(v['w_in'])} L={_um(v['l_in'])} nf=1",
        f"XM2 out g2 tail 0 {sk.NFET} W={_um(v['w_in'])} L={_um(v['l_in'])} nf=1",
        f"XM3 x g3 vdd vdd {sk.PFET} W={_um(v['w_ld'])} L={_um(v['l_ld'])} nf=1",
        f"XM4 out g4 vdd vdd {sk.PFET} W={_um(v['w_ld'])} L={_um(v['l_ld'])} nf=1",
        f"XM5 tail nb 0 0 {sk.NFET} W={_um(v['w_tail'])} L=1 nf=1",
        f"XMB nb nb 0 0 {sk.NFET} W={_um(v['w_tail'])} L=1 nf=1",
        f"Iref vdd nb {v['i_tail']:.6g}", "CL out 0 1p", ".control", "set numdgt=12",
    ]
    for k, d in enumerate(shifts):
        lines.append("destroy all")
        lines += [f"alter vt{i + 1} dc = {x:.12g}" for i, x in enumerate(d)]
        lines += ["op", f"let off{k} = v(out) - v(inp)", f"let idd{k} = i(vdd)",
                  f"print off{k}", f"print idd{k}"]
    lines += [".endc", ".end"]
    return "\n".join(lines) + "\n"


#: print's lines: twelve digits after the point, not echo's six figures.
VALUE = re.compile(r"^(off|idd)(\d+) = (\S+)\s*$", re.MULTILINE)


def simulate_batch(include: list[str], temp: float, shifts: list[tuple[float, ...]],
                   core: int | None = None) -> list[dict | None]:
    """One ngspice for a list of shifts: each run's offset and supply current."""
    with tempfile.TemporaryDirectory(prefix="bf-off-") as tmp:
        work = Path(tmp)
        (work / ".spiceinit").write_text(sk.SPICEINIT)
        (work / "run.cir").write_text(netlist(include, temp, shifts))
        cmd = ["ngspice", "-b", "run.cir"]
        if core is not None:
            cmd = ["taskset", "-c", str(core), *cmd]
        try:
            text = subprocess.run(cmd, cwd=work, capture_output=True, text=True,
                                  timeout=60 + 0.05 * len(shifts), check=False).stdout
        except subprocess.TimeoutExpired:
            text = ""
    got: dict[int, dict[str, float]] = {}
    for name, k, value in VALUE.findall(text):
        try:
            x = float(value)
        except ValueError:
            continue
        if math.isfinite(x):
            got.setdefault(int(k), {})[name] = x
    out: list[dict | None] = [None] * len(shifts)
    for k, vals in got.items():
        if k < len(shifts) and "off" in vals and "idd" in vals:
            out[k] = {METRIC: vals["off"], "idd_a": vals["idd"]}
    return out


class OffsetSim:
    """Batches of runs on a set of cores: each (corner, temperature) group
    split into one share a core, each share one ngspice, pinned."""

    def __init__(self, cores: list[int], pdk: Path) -> None:
        self.cores = list(cores)
        self.pdk = pdk
        self.free: queue.Queue[int] = queue.Queue()
        for c in self.cores:
            self.free.put(c)
        self.pool = ThreadPoolExecutor(len(self.cores))
        self._include: dict[str, list[str]] = {}
        self.runs = 0

    def include(self, corner: str) -> list[str]:
        if corner not in self._include:
            self._include[corner] = sk.slim_include(self.pdk, corner)
        return self._include[corner]

    def _job(self, corner: str, temp: float, idx: list[int], shifts: list) -> list:
        core = self.free.get()
        try:
            got = simulate_batch(self.include(corner), temp, shifts, core)
        finally:
            self.free.put(core)
        return list(zip(idx, got))

    def run(self, runs: list[tuple[str, float, tuple[float, ...]]]) -> list[dict | None]:
        """Each run is (corner, temperature, four shifts in volts)."""
        groups: dict[tuple[str, float], list[int]] = {}
        for i, (corner, temp, _) in enumerate(runs):
            groups.setdefault((corner, float(temp)), []).append(i)
        jobs = []
        for (corner, temp), idx in groups.items():
            share = min(MAX_PER_JOB, math.ceil(len(idx) / len(self.cores)))
            for j in range(0, len(idx), share):
                part = idx[j:j + share]
                jobs.append(self.pool.submit(self._job, corner, temp, part,
                                             [tuple(runs[i][2]) for i in part]))
        out: list[dict | None] = [None] * len(runs)
        for job in jobs:
            for i, got in job.result():
                out[i] = got
        self.runs += len(runs)
        return out


# -- the reference ------------------------------------------------------------

def tail(c: float) -> float:
    """Phi(-c), accurate far into the tail."""
    return 0.5 * math.erfc(c / math.sqrt(2.0))


def sigma_of(p: float) -> float:
    return -statistics.NormalDist().inv_cdf(p)


class Corner:
    """The offset at one corner as a function of standard normal u (four)."""

    def __init__(self, sim: OffsetSim, corner: str) -> None:
        self.sim, self.corner = sim, corner
        self.sims = 0

    def offsets(self, us: np.ndarray) -> np.ndarray:
        us = np.atleast_2d(us)
        got = self.sim.run([(self.corner, TEMP, tuple(float(x) for x in SIGMAS * u))
                            for u in us])
        self.sims += len(us)
        return np.array([np.nan if g is None else g[METRIC] for g in got])


def mpfp(f: Corner, side: int, limit: float, h: float = 0.02, tol: float = 1e-7,
         iters: int = 40) -> dict:
    """HL-RF: the nearest u at which side * offset reaches the limit."""
    eye = np.eye(len(DEVICES))
    u = np.zeros(len(DEVICES))
    path = []
    for _ in range(iters):
        vals = f.offsets(np.vstack([u, u + h * eye, u - h * eye]))
        if np.isnan(vals).any():
            raise RuntimeError(f"{f.corner}: an operating point failed near {u}")
        g0 = limit - side * vals[0]
        grad = -side * (vals[1:5] - vals[5:9]) / (2 * h)
        new = ((grad @ u - g0) / (grad @ grad)) * grad
        path.append(float(np.linalg.norm(new)))
        step = float(np.linalg.norm(new - u))
        u = new
        if step < tol:
            break
    else:
        raise RuntimeError(f"{f.corner}: HL-RF did not settle: {path[-5:]}")
    g_end = float(limit - side * f.offsets(u)[0])
    return {"u": u, "beta": float(np.linalg.norm(u)), "iterations": len(path),
            "g_at_point_v": g_end}


def lines(f: Corner, side: int, limit: float, u_star: np.ndarray, n: int,
          tol: float = 1e-9, iters: int = 30) -> dict:
    """Line sampling on an n x n x n Gauss-Hermite grid across u*'s direction."""
    beta = float(np.linalg.norm(u_star))
    a = u_star / beta
    basis = np.linalg.svd(a[None, :])[2][1:]          # three unit vectors across a
    x, w = np.polynomial.hermite_e.hermegauss(n)
    w = w / math.sqrt(2.0 * math.pi)
    nodes = np.array(list(itertools.product(range(n), repeat=len(DEVICES) - 1)))
    across = x[nodes] @ basis                          # m points on the plane
    weight = np.prod(w[nodes], axis=1)
    m = len(across)

    def g(c: np.ndarray, rows: np.ndarray) -> np.ndarray:
        vals = f.offsets(c[:, None] * a[None, :] + across[rows])
        if np.isnan(vals).any():
            raise RuntimeError(f"{f.corner}: an operating point failed on a line")
        return limit - side * vals

    every = np.arange(m)
    c0, c1 = np.full(m, beta - 0.25), np.full(m, beta + 0.25)
    g0, g1 = g(c0, every), g(c1, every)
    falls = bool(np.all(g1 < g0))
    if not falls:
        raise RuntimeError(f"{f.corner}: the offset does not move toward the limit "
                           "along every line")
    left = every
    for _ in range(iters):
        c2 = c1[left] - g1[left] * (c1[left] - c0[left]) / (g1[left] - g0[left])
        g2 = g(c2, left)
        c0[left], g0[left] = c1[left], g1[left]
        c1[left], g1[left] = c2, g2
        done = (np.abs(c1[left] - c0[left]) < tol) | (g1[left] == g0[left])
        left = left[~done]
        if not len(left):
            break
    else:
        raise RuntimeError(f"{f.corner}: {len(left)} lines found no root")
    p = float(np.sum(weight * np.array([tail(c) for c in c1])))
    return {"n": n, "lines": m, "p": p, "c_min": float(c1.min()),
            "c_max": float(c1.max()), "offset_falls_along_every_line": falls,
            "largest_miss_v": float(np.max(np.abs(g1)))}


def side_reference(f: Corner, side: int, limit: float) -> dict:
    point = mpfp(f, side, limit)
    out = {"side": "above +limit" if side > 0 else "below -limit",
           "beta": point["beta"], "form": tail(point["beta"]),
           "most_probable_failure_point_v": [float(x) for x in SIGMAS * point["u"]],
           "hlrf_iterations": point["iterations"]}
    grids = [lines(f, side, limit, point["u"], n) for n in (3, 5, 7)]
    out["quadrature"] = grids
    out["p"] = grids[-1]["p"]
    out["change_5_to_7"] = abs(grids[-1]["p"] - grids[-2]["p"]) / grids[-1]["p"]
    return out


def corner_reference(sim: OffsetSim, corner: str, limit: float) -> dict:
    f = Corner(sim, corner)
    nominal = float(f.offsets(np.zeros(len(DEVICES)))[0])
    h = 0.02
    eye = np.eye(len(DEVICES))
    vals = f.offsets(np.vstack([h * eye, -h * eye]))
    grad = (vals[:4] - vals[4:]) / (2 * h)
    sides = [side_reference(f, s, limit) for s in (1, -1)]
    p = sum(s["p"] for s in sides)
    return {"corner": corner, "systematic_offset_v": nominal,
            "offset_sigma_linear_v": float(np.linalg.norm(grad)),
            "sensitivity_per_sigma_v": [float(x) for x in grad],
            "sides": sides, "failure_probability": p, "sigma_equivalent": sigma_of(p),
            "quadrature_change_5_to_7": max(s["change_5_to_7"] for s in sides),
            "simulations": f.sims}


def plain_check(sim: OffsetSim, corner: str, n: int, seed: int) -> dict:
    """The method against plain Monte Carlo, at a limit that fails about 2 %
    of the time (from the linear model), where plain Monte Carlo is precise."""
    f = Corner(sim, corner)
    mu = float(f.offsets(np.zeros(len(DEVICES)))[0])
    eye = np.eye(len(DEVICES))
    vals = f.offsets(np.vstack([0.02 * eye, -0.02 * eye]))
    s = float(np.linalg.norm((vals[:4] - vals[4:]) / 0.04))

    def lin(lim):
        return tail((lim - mu) / s) + tail((lim + mu) / s)
    lo, hi = abs(mu), abs(mu) + 10 * s
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        lo, hi = (mid, hi) if lin(mid) > 0.02 else (lo, mid)
    limit = float(f"{0.5 * (lo + hi):.4g}")
    quad = sum(side_reference(f, sd, limit)["p"] for sd in (1, -1))
    rng = np.random.default_rng(seed)
    fails = done = 0
    t0 = time.monotonic()
    while done < n:
        k = min(50_000, n - done)
        off = f.offsets(rng.standard_normal((k, len(DEVICES))))
        fails += int(np.sum(np.isnan(off) | (np.abs(off) > limit)))
        done += k
    p = fails / n
    half = 1.96 * math.sqrt(p * (1 - p) / n)
    return {"corner": corner, "limit_v": limit, "quadrature": quad,
            "plain_monte_carlo": p, "plain_ci95": [p - half, p + half],
            "plain_runs": n, "plain_failures": fails,
            "agrees": bool(p - half <= quad <= p + half),
            "plain_seconds": round(time.monotonic() - t0, 1)}


def reference(sim: OffsetSim, limit: float = LIMIT, *, check_runs: int = 200_000) -> dict:
    corners = [corner_reference(sim, c, limit) for c in CORNERS]
    worst = max(corners, key=lambda c: c["failure_probability"])
    checks = [plain_check(sim, c, check_runs, seed=i) for i, c in enumerate(CORNERS)]
    return {"limit_v": limit, "worst_corner": worst["corner"], "corners": corners,
            "method_checks": checks}


def environment() -> dict:
    out = subprocess.run(["ngspice", "-v"], capture_output=True, text=True).stdout
    m = re.search(r"ngspice-(\S+)", out)
    return {"simulator": f"ngspice {m.group(1) if m else '?'}",
            "pdk": "SKY130 (open_pdks 1689ac3f), slim model library, 27 C"}


def main() -> None:
    arg = sys.argv[1] if len(sys.argv) > 1 else "0,1,2,3"
    cores = [int(c) for c in arg.split(",")] if "," in arg else list(range(int(arg)))
    sim = OffsetSim(cores, sk.pdk_dir())
    t0 = time.monotonic()
    ref = reference(sim)
    out = {"what": __doc__.split("\n\n")[0].replace("\n", " "),
           "environment": {**environment(), "cores": cores},
           "design": DESIGN, "a_vt_v_m": A_VT, "variations": VARIATIONS,
           "spec": SPEC, "expression": EXPR, "corners": list(CORNERS), "temp_c": TEMP,
           **ref, "simulations": sim.runs, "seconds": round(time.monotonic() - t0, 1)}
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    for c in ref["corners"]:
        print(f"{c['corner']}: offset {1e3 * c['systematic_offset_v']:+.3f} mV, sigma "
              f"{1e3 * c['offset_sigma_linear_v']:.3f} mV, P {c['failure_probability']:.4g} "
              f"({c['sigma_equivalent']:.3f} sigma), quadrature change "
              f"{100 * c['quadrature_change_5_to_7']:.3f} %")
    for k in ref["method_checks"]:
        print(f"check {k['corner']} at {1e3 * k['limit_v']:.3f} mV: quadrature "
              f"{k['quadrature']:.5g}, plain {k['plain_monte_carlo']:.5g} "
              f"({k['plain_ci95'][0]:.5g} to {k['plain_ci95'][1]:.5g}), "
              f"agrees {k['agrees']}")
    print(f"wrote {OUT} ({out['simulations']} simulations, {out['seconds']} s)")


if __name__ == "__main__":
    main()
