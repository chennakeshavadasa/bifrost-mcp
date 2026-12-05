"""High-sigma yield, on limit states whose failure rates are known exactly.

The "simulator" is a formula of the standard normal variation xi, so the
true failure probability is Phi(-beta) for a plane at distance beta,
2 Phi(-beta) for a slab, and a one-dimensional integral for a curved
boundary. Every estimate is checked against that truth, and so is the
claim that the interval covers it.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from bifrost_mcp.highsigma import HighSigma, HighSigmaError, make_variations
from bifrost_mcp.ocean import SimRow, SimTable


def phi_tail(z: float) -> float:
    """P(N(0,1) > z)."""
    return 0.5 * math.erfc(z / math.sqrt(2))


A = np.array([1.0, 2.0, -1.0]) / math.sqrt(6.0)     # a unit direction in 3-D
VARS = {f"x{i}": {"nominal": 0.0, "sigma": 1.0} for i in range(3)}


def run(model, spec, *, seed=0, fail=lambda label: False, variations=VARS, **kw):
    hs = HighSigma("t", "b", make_variations(variations), spec, seed=seed, **kw)
    names = list(variations)
    while True:
        cands = hs.next_batch()
        if not cands:
            return hs, hs.result()
        rows = []
        for c in cands:
            xi = np.array([(c.values[n] - variations[n]["nominal"]) / variations[n]["sigma"]
                           for n in names])
            rows.append(SimRow(c.label, "error") if fail(c.label)
                        else SimRow(c.label, "ok", metrics=model(xi)))
        hs.take(SimTable(bench="b", rows=rows, complete=True))


def plane(xi):
    return {"offset": float(A @ xi)}


@pytest.mark.parametrize("beta", [5.0, 6.0])
def test_a_plane_at_beta_sigma_gives_phi_of_minus_beta(beta) -> None:
    _, out = run(plane, {"offset": {"max": beta}})
    truth = phi_tail(beta)
    lo, hi = out["ci95"]
    assert lo <= truth <= hi
    assert out["failure_probability"] == pytest.approx(truth, rel=0.15)
    assert out["sigma_equivalent"] == pytest.approx(beta, abs=0.05)
    assert out["simulations"] <= 3000          # plain Monte Carlo: about 400 / p
    assert out["verdict"] == "estimate with a 95 % confidence interval"


def test_the_shift_is_the_most_probable_failure_point() -> None:
    _, out = run(plane, {"offset": {"max": 5.0}})
    [region] = out["regions"]
    at = np.array([region["at"][f"x{i}"] for i in range(3)])
    assert np.linalg.norm(at - 5.0 * A) < 0.15
    assert out["nearest_failure_sigma_model"] == pytest.approx(5.0, abs=0.1)


def test_two_failure_regions_are_both_found_and_sampled() -> None:
    _, out = run(plane, {"offset": {"min": -5.0, "max": 5.0}})
    assert len(out["regions"]) == 2
    truth = 2 * phi_tail(5.0)
    lo, hi = out["ci95"]
    assert lo <= truth <= hi
    assert out["failure_probability"] == pytest.approx(truth, rel=0.15)


def test_a_curved_boundary_with_off_axis_failure_points() -> None:
    """Failure where xi0 + 0.1 xi1^2 > 6: the nearest points are off the axis."""
    t = np.linspace(-12, 12, 40001)
    tail = np.vectorize(phi_tail)(6.0 - 0.1 * t * t)
    truth = float(np.sum(np.exp(-t * t / 2) / math.sqrt(2 * math.pi) * tail) * (t[1] - t[0]))
    _, out = run(lambda xi: {"m": float(xi[0] + 0.1 * xi[1] ** 2)}, {"m": {"max": 6.0}})
    lo, hi = out["ci95"]
    assert lo <= truth <= hi
    assert out["failure_probability"] == pytest.approx(truth, rel=0.15)
    assert out["nearest_failure_sigma_model"] < 6.0   # sqrt(35) = 5.92, not 6


def test_the_weight_is_exactly_the_likelihood_ratio() -> None:
    hs, _ = run(plane, {"offset": {"max": 5.0}})
    shift = np.array(hs.regions[0]["xi"])
    hs.regions = [{"xi": shift, "share": 1.0}]
    for xi in np.random.default_rng(1).standard_normal((5, 3)):
        expected = -float(xi @ shift) + 0.5 * float(shift @ shift)
        assert hs._log_weight(xi) == pytest.approx(expected, rel=1e-12, abs=1e-12)


def test_variations_with_real_units_map_back_to_standard_normals() -> None:
    """nominal 0.4 V, sigma 3 mV: a 5-sigma shift is 15 mV."""
    var = {"vth": {"nominal": 0.4, "sigma": 0.003}, "beta_mult": {"nominal": 1.0, "sigma": 0.01}}
    _, out = run(lambda xi: {"dv": float(xi[0])}, {"dv": {"max": 5.0}}, variations=var)
    [region] = out["regions"]
    assert region["at"]["vth"] == pytest.approx(0.4 + 5 * 0.003, abs=5e-4)
    assert out["failure_probability"] == pytest.approx(phi_tail(5.0), rel=0.15)


def test_it_is_an_estimate_with_an_interval_and_its_assumptions() -> None:
    _, out = run(plane, {"offset": {"max": 5.0}})
    assert out["kind"] == "estimate"
    assert out["ci95"][0] < out["failure_probability"] < out["ci95"][1]
    assert "An estimate, not a bound" in out["headline"]
    assert any("region the search did not find" in a for a in out["assumptions"])
    assert any("every pass and fail" in a for a in out["assumptions"])


def test_the_same_seed_gives_the_same_answer() -> None:
    _, a = run(plane, {"offset": {"max": 5.0}}, seed=4)
    _, b = run(plane, {"offset": {"max": 5.0}}, seed=4)
    assert a["failure_probability"] == b["failure_probability"]


def test_a_run_that_did_not_finish_counts_as_a_failure() -> None:
    _, out = run(plane, {"offset": {"max": 5.0}}, fail=lambda label: label.endswith("7"))
    assert out["simulations_that_did_not_run"] > 0
    assert out["failing_samples"] >= out["simulations_that_did_not_run"]


def test_a_nominal_point_that_fails_is_refused() -> None:
    hs, out = run(plane, {"offset": {"max": -1.0}})
    assert hs.done and "nominal point does not meet the spec" in out["reason"]
    assert out["samples"] == 0 and out["failure_probability"] is None


def test_no_failure_within_reach_is_a_prediction_not_an_estimate() -> None:
    _, out = run(lambda xi: {"m": float(0.01 * xi[0])}, {"m": {"max": 1.0}})
    assert "no failure within 8 sigma" in out["reason"]
    assert "predicted, not estimated" in out["reason"]
    assert out["failure_probability"] is None and out["samples"] == 0


@pytest.mark.parametrize("variations, match", [
    ({}, "give the variation"),
    ({"v": {"nominal": 0, "sigma": 0}}, "sigma must be positive"),
    ({"v": {"nominal": "0", "sigma": 1}}, "nominal must be a number"),
    ({"1bad": {"nominal": 0, "sigma": 1}}, "not a design variable"),
    ({f"v{i}": {"nominal": 0, "sigma": 1} for i in range(13)}, "at most 12"),
])
def test_bad_variations_are_refused(variations, match) -> None:
    with pytest.raises(HighSigmaError, match=match):
        make_variations(variations)


def test_a_budget_too_small_to_sample_is_refused() -> None:
    with pytest.raises(HighSigmaError, match="at least 500 samples"):
        HighSigma("t", "b", make_variations(VARS), {"offset": {"max": 5}}, max_sims=300)
