"""The surrogate: a Gaussian process per metric, with uncertainty it can back.

Every test is on a function whose answer is known, so "the model is right"
and "the model knows when it is not" are both checked against the truth.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from bifrost_mcp import surrogate as sg
from bifrost_mcp.ocean import parse_table


def grid(n: int) -> np.ndarray:
    return np.linspace(0.0, 1.0, n)[:, None]


# ------------------------------------------------------------------ the GP
def test_a_smooth_curve_is_learned_and_the_truth_sits_in_the_band() -> None:
    rng = np.random.default_rng(0)
    x = rng.random((15, 1))
    f = lambda t: np.sin(6 * t[:, 0]) + 0.5 * t[:, 0]
    gp = sg.GaussianProcess().fit(x, f(x))
    xs = grid(101)
    mu, sd = gp.predict(xs)
    assert np.max(np.abs(mu - f(xs))) < 0.05
    assert np.mean(np.abs(mu - f(xs)) <= 1.96 * sd + 1e-9) >= 0.95


def test_uncertainty_grows_away_from_the_data() -> None:
    x = np.array([[0.0], [0.1], [0.2], [0.3]])
    gp = sg.GaussianProcess().fit(x, np.sin(4 * x[:, 0]))
    _, near = gp.predict(np.array([[0.15]]))
    _, far = gp.predict(np.array([[0.95]]))
    assert far[0] > 10 * near[0]


def test_an_input_that_does_not_matter_gets_a_long_length_scale() -> None:
    rng = np.random.default_rng(1)
    x = rng.random((40, 3))
    y = np.sin(5 * x[:, 0]) + 0.1 * x[:, 1]                  # x2 is ignored
    gp = sg.GaussianProcess().fit(x, y)
    assert gp.lengths[0] < gp.lengths[1] <= gp.lengths[2]
    assert gp.lengths[2] > 5


def test_the_gradient_is_the_gradient() -> None:
    rng = np.random.default_rng(2)
    x, y = rng.random((12, 2)), rng.standard_normal(12)
    sq = (x[:, None, :] - x[None, :, :]) ** 2
    theta = np.array([math.log(0.3), math.log(0.7), 0.2, math.log(1e-3)])
    _, grad = sg.GaussianProcess._objective(theta, x, y, sq, True)
    num = [(sg.GaussianProcess._objective(theta + e, x, y, sq, True)[0]
            - sg.GaussianProcess._objective(theta - e, x, y, sq, True)[0]) / 2e-6
           for e in np.eye(4) * 1e-6]
    assert np.allclose(grad, num, rtol=1e-4, atol=1e-4)


def test_leave_one_out_matches_refitting_without_the_point() -> None:
    rng = np.random.default_rng(3)
    x = rng.random((10, 1))
    y = np.cos(3 * x[:, 0])
    gp = sg.GaussianProcess().fit(x, y)
    mu, _ = gp.loo()
    # Same hyperparameters, point 4 left out, solved directly.
    keep = np.arange(10) != 4
    k = gp.signal * sg.matern52(x[keep], x[keep], gp.lengths)
    k[np.diag_indices_from(k)] += gp.noise + 1e-10
    ks = gp.signal * sg.matern52(x[4:5], x[keep], gp.lengths)
    ys = (y[keep] - gp.mean) / gp.sd
    direct = gp.mean + gp.sd * (ks @ np.linalg.solve(k, ys))[0]
    assert mu[4] == pytest.approx(direct, rel=1e-6, abs=1e-9)


def test_a_model_that_cannot_predict_says_so() -> None:
    rng = np.random.default_rng(4)
    x = rng.random((30, 2))
    y = rng.standard_normal(30)                              # pure noise
    q = sg.GaussianProcess().fit(x, y).quality()
    assert q["loo_r2"] < 0.5 and "do not rely" in q["verdict"]


def test_too_few_points_is_refused_and_a_few_is_labelled() -> None:
    with pytest.raises(sg.SurrogateError, match="three"):
        sg.GaussianProcess().fit(np.zeros((2, 1)), np.zeros(2))
    q = sg.GaussianProcess().fit(grid(5), np.sin(grid(5)[:, 0])).quality()
    assert "too few" in q["verdict"]


# ------------------------------------------------------- tables and spaces
TABLE = """AGRES v=1 bench=agent_scratch/ota_5t_tb_ideal tags=process,temp,v_VDD,w_in
{rows}
AGEND rows={n}"""


def table(points: list[tuple[str, float, float, float]], extra: str = "") -> str:
    rows = []
    for i, (proc, temp, vdd, w) in enumerate(points):
        gain = 40 + 8 * math.log10(w / 1e-6) - 0.02 * (temp - 27) + (proc == "ss") * -2
        rows.append(f"ROW run=r{i} process={proc} temp={temp:g} v_VDD={vdd:g} "
                    f"w_in={w:g} status=ok dc_gain_db={gain:.6g}{extra}")
    return TABLE.format(rows="\n".join(rows), n=len(rows))


def test_rows_come_from_the_tags_and_the_metrics() -> None:
    t = parse_table(table([("tt", 27, 0.9, 2e-6), ("ss", -40, 0.81, 4e-6)]))
    rows, why = sg.rows_from_table(t, "pvt.txt")
    assert why == "" and len(rows) == 2
    assert rows[1]["inputs"] == {"process": "ss", "temp": -40.0, "v_VDD": 0.81,
                                 "w_in": 4e-6}
    assert rows[1]["metrics"]["dc_gain_db"] == pytest.approx(40 + 8 * math.log10(4) + 1.34 - 2)


def test_a_monte_carlo_table_teaches_nothing_and_says_why() -> None:
    mc = parse_table("AGRES v=1 bench=a/b kind=mc variation=mismatch iterations=2\n"
                     "ROW run=i1 iteration=1 status=ok g=1\nAGEND rows=1")
    rows, why = sg.rows_from_table(mc)
    assert rows == [] and "does not record" in why


def test_the_space_keeps_what_varies_on_a_sensible_scale() -> None:
    space = sg.Space.infer([
        {"process": "tt", "temp": 27.0, "v_VDD": 0.9, "w_in": 1e-6, "same": 1.0},
        {"process": "ss", "temp": 125.0, "v_VDD": 0.9, "w_in": 1e-4, "same": 1.0}])
    by = {i.name: i for i in space.inputs}
    assert set(by) == {"process", "temp", "w_in"}          # v_VDD and same are constant
    assert by["w_in"].scale == "log" and by["temp"].scale == "lin"
    assert by["process"].levels == ["ss", "tt"] and space.dims == 4


def test_a_bench_model_predicts_a_corner_it_has_not_seen_and_flags_extrapolation() -> None:
    pts = [(p, t, 0.9, w) for p in ("tt", "ss") for t in (-40, 27, 125)
           for w in (1e-6, 2e-6, 4e-6, 8e-6)]
    held_out = ("ss", 27, 0.9, 3e-6)
    rows, _ = sg.rows_from_table(parse_table(table(pts)))
    model = sg.fit("agent_scratch/ota_5t_tb_ideal", rows)
    assert model.quality()["dc_gain_db"]["loo_r2"] > 0.99
    proc, temp, _vdd, w = held_out
    truth = 40 + 8 * math.log10(w / 1e-6) - 0.02 * (temp - 27) - 2
    [inside] = model.predict([{"process": proc, "temp": temp, "w_in": w}])
    got = inside["metrics"]["dc_gain_db"]
    assert abs(got["mean"] - truth) < 0.05 and "extrapolating" not in inside
    [outside] = model.predict([{"process": "tt", "temp": 27, "w_in": 6e-5}])
    assert "w_in is outside the range simulated" in outside["extrapolating"]
    assert outside["metrics"]["dc_gain_db"]["sd"] > 10 * got["sd"]
    with pytest.raises(sg.SurrogateError, match="never simulated"):
        model.predict([{"process": "ff", "temp": 27, "w_in": 2e-6}])


def test_nothing_varying_is_refused_with_the_reason() -> None:
    rows, _ = sg.rows_from_table(parse_table(table([("tt", 27, 0.9, 2e-6)] * 4)))
    with pytest.raises(sg.SurrogateError, match="nothing varies"):
        sg.fit("b", rows)


def test_normal_helpers_agree_with_the_standard_library() -> None:
    assert float(sg.cdf(-1.0)) == pytest.approx(0.158655254, rel=1e-8)
    assert sg.inv_cdf(0.975) == pytest.approx(1.959963985, rel=1e-8)


def test_an_input_simulated_at_two_values_is_flagged_between_them() -> None:
    """Leave-one-out cannot see this gap: every run has a twin at its level."""
    rows = [{"run": f"r{i}", "inputs": {"w": 1e-6 * 2 ** (i % 7), "l": (1e-7, 4e-7)[i % 2]},
             "metrics": {"g": 10 * math.log10(2 ** (i % 7)) + 12 * (i % 2)}}
            for i in range(14)]
    model = sg.fit("b", rows)
    assert model.sparse.keys() == {"l"}
    assert model.warnings()[0].startswith("l: only 2 values simulated")
    on, between = model.predict([{"w": 4e-6, "l": 4e-7}, {"w": 4e-6, "l": 2e-7}])
    assert "extrapolating" not in on
    assert "l lies between the only 2 values simulated" in between["extrapolating"]
