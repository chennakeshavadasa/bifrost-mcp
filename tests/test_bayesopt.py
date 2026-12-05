"""Surrogate-guided sizing, on problems whose answers are known.

The optimiser here is driven exactly as the tools drive it: a round of
candidates, a results table back. The "simulator" is a formula, so every
claim (it meets the spec, it found the optimum, it never leaves the bounds,
it proposes only what was simulated) is checked against the truth.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from bifrost_mcp.bayesopt import BayesOpt
from bifrost_mcp.ocean import SimRow, SimTable
from bifrost_mcp.optimiser import OptimiseError, make_variables

KP, LAM, VDD = 200e-6, 0.08e-6, 1.8


def ota(w_in: float, l_in: float, i_tail: float) -> dict:
    """A square-law 5T OTA; its constrained optimum is known exactly."""
    i_d = i_tail / 2
    gm = math.sqrt(2 * KP * (w_in / l_in) * i_d)
    return {"dc_gain_db": 20 * math.log10(gm * (l_in / (LAM * i_d)) / 2),
            "ugbw_hz": gm / (2 * math.pi * 1e-12),
            "vov_v": math.sqrt(2 * i_d / (KP * w_in / l_in)),
            "power_w": VDD * i_tail}


VARS = {"w_in": {"min": 1e-6, "max": 200e-6, "start": 10e-6},
        "l_in": {"min": 0.2e-6, "max": 4e-6, "start": 1e-6},
        "i_tail": {"min": 2e-6, "max": 400e-6, "start": 50e-6}}
SPEC = {"dc_gain_db": {"min": 40}, "ugbw_hz": {"min": 50e6}, "vov_v": {"min": 0.1}}
OPTIMUM = VDD * 2 * math.pi * 1e-12 * 50e6 * 0.1       # 56.5 uW, by hand


def drive(bo: BayesOpt, model, *, fail=lambda values: False) -> list:
    seen = []
    while True:
        cands = bo.next_batch()
        if not cands:
            return seen
        rows = [SimRow(c.label, "error") if fail(c.values) else
                SimRow(c.label, "ok", metrics=model(**c.values)) for c in cands]
        bo.take(SimTable(bench="b", rows=rows, complete=True))
        seen += cands


def make(objective=None, spec=SPEC, variables=VARS, **kw) -> BayesOpt:
    return BayesOpt(name="t", bench="b", variables=make_variables(variables),
                    spec=spec, objective=objective, **kw)


@pytest.fixture(scope="module")
def solved():
    bo = make({"metric": "power_w", "goal": "min"}, max_sims=60, seed=1)
    return bo, drive(bo, ota)


def test_it_meets_the_spec_and_lands_near_the_known_optimum(solved) -> None:
    bo, _ = solved
    out = bo.result()
    assert out["meets_spec"] is True
    assert out["best"]["metrics"]["power_w"] <= OPTIMUM * 1.02
    assert out["simulations"] <= 60 and out["first_meets_spec_at"] is not None


def test_it_never_leaves_the_designers_bounds(solved) -> None:
    _, seen = solved
    for cand in seen:
        for name, value in cand.values.items():
            assert VARS[name]["min"] * (1 - 1e-6) <= value <= VARS[name]["max"] * (1 + 1e-6)


def test_the_proposal_is_a_point_that_was_simulated(solved) -> None:
    bo, seen = solved
    best = bo.result()["best"]
    assert best["values"] in [c.values for c in seen]
    assert best["metrics"] == pytest.approx(ota(**best["values"]))
    assert "simulated, not predicted" in bo.result()["note"]


def test_the_first_round_is_the_start_and_a_space_filling_design() -> None:
    bo = make({"metric": "power_w", "goal": "min"}, batch=4)
    first = bo.next_batch()
    assert first[0].label.endswith("_start")
    assert first[0].values == {k: v["start"] for k, v in VARS.items()}
    assert len(first) == 2 * len(VARS) + 1
    units = np.array([[v.to_unit(c.values[v.name]) for v in bo.variables] for c in first[1:]])
    for j in range(units.shape[1]):                    # one point per stratum
        strata = np.floor(units[:, j] * len(units)).astype(int)
        assert sorted(strata) == list(range(len(units)))


def test_a_round_is_a_batch_of_distinct_points() -> None:
    bo = make({"metric": "power_w", "goal": "min"}, batch=4, seed=3)
    drive_one = bo.next_batch()
    bo.take(SimTable(rows=[SimRow(c.label, "ok", metrics=ota(**c.values)) for c in drive_one]))
    second = bo.next_batch()
    assert len(second) == 4
    units = np.array([[v.to_unit(c.values[v.name]) for v in bo.variables] for c in second])
    gaps = [np.linalg.norm(units[i] - units[j]) for i in range(4) for j in range(i)]
    assert min(gaps) > 0.01


def test_without_an_objective_it_centres_the_design() -> None:
    """a = x must be >= 1 and <= 3: the margins balance at x = 1.5 (0.5 each)."""
    def model(x: float) -> dict:
        return {"a": x}
    bo = BayesOpt(name="c", bench="b",
                  variables=make_variables({"x": {"min": 0.5, "max": 4, "start": 0.6,
                                                  "scale": "lin"}}),
                  spec={"a": {"min": 1, "max": 3}}, objective=None, max_sims=30, seed=0)
    drive(bo, model)
    assert bo.result()["best"]["values"]["x"] == pytest.approx(1.5, abs=0.03)


def test_a_failed_run_is_never_the_best_and_the_search_goes_on() -> None:
    bo = make({"metric": "power_w", "goal": "min"}, max_sims=40, seed=2)
    seen = drive(bo, ota, fail=lambda v: v["i_tail"] < 40e-6)
    failed = [c for c in seen if c.status == "failed"]
    assert failed and bo.best.status == "scored"
    assert bo.best.values["i_tail"] >= 40e-6


def test_the_same_seed_gives_the_same_search() -> None:
    a = make({"metric": "power_w", "goal": "min"}, max_sims=20, seed=5)
    b = make({"metric": "power_w", "goal": "min"}, max_sims=20, seed=5)
    assert [c.values for c in drive(a, ota)] == [c.values for c in drive(b, ota)]


def test_the_budget_is_a_hard_limit() -> None:
    bo = make({"metric": "power_w", "goal": "min"}, max_sims=10, batch=4)
    assert len(drive(bo, ota)) <= 10 and bo.done


def test_a_spec_with_no_limit_is_refused() -> None:
    with pytest.raises(OptimiseError, match="no limits"):
        make(spec={"dc_gain_db": {}})
